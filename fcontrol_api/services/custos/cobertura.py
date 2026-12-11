"""Validação da cobertura de pernoites no cadastro e na simulação."""


def erros_cobertura_pernoites(pernoites, *, tem_diarias: bool) -> list[str]:
    ordenados = sorted(pernoites, key=lambda p: (p.data_ini, p.data_fim))
    for i, anterior in enumerate(ordenados):
        for proximo in ordenados[i + 1 :]:
            if proximo.data_ini > anterior.data_fim:
                break
            if (anterior.data_ini, anterior.data_fim) == (
                proximo.data_ini,
                proximo.data_fim,
            ) or proximo.data_ini < anterior.data_fim:
                return ['- Há pernoites duplicados ou com datas sobrepostas']
            # Na fronteira compartilhada, o primeiro trecho normalmente
            # exclui o último dia. Meia diária nele e remuneração no próximo
            # trecho pagariam a mesma data duas vezes.
            if (
                tem_diarias
                and anterior.meia_diaria
                and (
                    proximo.data_fim > proximo.data_ini or proximo.meia_diaria
                )
            ):
                return ['- Meia diária em conflito com o próximo pernoite']
    return []


def erros_meia_diaria_mesmo_dia(
    pernoites, data_unica, *, tem_diarias: bool
) -> list[str]:
    """Período de uma única data com `c/d` exige pernoite com meia diária.

    `data_unica` é a data do período inteiro (missão ou simulação) quando
    ele começa e termina no mesmo dia; `None` dispensa a regra. Um trecho
    isolado de um dia dentro de período maior não entra aqui. Somente `g`
    fica dispensado: meia diária não altera a gratificação. Sem pernoite
    algum, o erro é o da regra de ao menos um pernoite, não deste.
    """
    if data_unica is None or not tem_diarias or not pernoites:
        return []
    if not any(
        p.meia_diaria and p.data_ini == data_unica == p.data_fim
        for p in pernoites
    ):
        return [
            '- Para missão com afastamento e regresso no mesmo dia e '
            'participantes em diária ou comissionamento, marque a meia '
            'diária no pernoite'
        ]
    return []


def erros_encadeamento_pernoites(
    pernoites, afast_date, regres_date
) -> list[str]:
    """Missão nacional: pernoites contínuos do afastamento ao regresso.

    O 1º começa na data do afastamento, cada um começa na data em que o
    anterior termina, a mesma cidade não se repete em pernoites seguidos e o
    último termina na data do regresso. Pernoite sem noite (início = fim) só
    vale como o último, com meia diária, ou na missão de uma data só: em outra
    posição ele não paga nada e serviria para contornar a cidade repetida. Só
    datas, sem hora. Pernoite invertido ou fora do período já tem mensagem
    própria e dispensa esta regra; sobreposição também tem a sua
    (`erros_cobertura_pernoites`), então aqui só entra a lacuna. Missão
    internacional não passa por aqui.
    """
    if not pernoites or any(
        p.data_fim < p.data_ini
        or p.data_ini < afast_date
        or p.data_fim > regres_date
        for p in pernoites
    ):
        return []

    def _cidade(p) -> str:
        return f'{p.cidade.nome}-{p.cidade.uf}'.upper()

    ordenados = sorted(pernoites, key=lambda p: (p.data_ini, p.data_fim))
    erros: list[str] = []
    primeiro = ordenados[0]
    # Com sobreposição, o último da ordenação pode não ser o que termina por
    # último; o fim do período coberto é o maior fim.
    ultimo = max(ordenados, key=lambda p: (p.data_fim, p.data_ini))
    if primeiro.data_ini != afast_date:
        erros.append(
            f'- O primeiro pernoite ({_cidade(primeiro)}) deve começar na '
            f'data do afastamento ({afast_date:%d/%m/%Y})'
        )
    if afast_date != regres_date:
        for p in ordenados:
            if p.data_ini == p.data_fim and not (
                p is ultimo and p.meia_diaria
            ):
                erros.append(
                    f'- Pernoite em {_cidade(p)} sem noite: só o último, '
                    'com meia diária, pode começar e terminar no mesmo dia'
                )
    for anterior, proximo in zip(ordenados, ordenados[1:]):
        if proximo.data_ini > anterior.data_fim:
            erros.append(
                f'- Pernoite em {_cidade(proximo)} deve começar em '
                f'{anterior.data_fim:%d/%m/%Y}, quando termina o anterior'
            )
        if proximo.cidade_id == anterior.cidade_id:
            erros.append(
                f'- {_cidade(proximo)} não pode se repetir em pernoites '
                'seguidos: junte-os num pernoite só'
            )
    if ultimo.data_fim != regres_date:
        erros.append(
            f'- O último pernoite ({_cidade(ultimo)}) deve terminar na '
            f'data do regresso ({regres_date:%d/%m/%Y})'
        )
    return erros
