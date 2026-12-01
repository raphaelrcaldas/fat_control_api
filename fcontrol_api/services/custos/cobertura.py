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
