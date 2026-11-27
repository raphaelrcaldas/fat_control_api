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
