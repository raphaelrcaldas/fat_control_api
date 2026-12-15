"""Leitura do cache de custos para o frontend.

`custo_missao` e `totais_combinacao` leem o `CacheMissaoV2` já avaliado por
`integridade.avaliar_cache` e montam a estrutura consumida pelas telas. Não
recalculam nada: combinação sem cache utilizável (`estrutura_invalida`)
retorna zerada, registra em log e sinaliza `custo_inconsistente` em vez de
produzir dinheiro errado silenciosamente. Qualquer situação diferente de
`ok` (inclusive `formula_anterior`) liga o aviso; nos demais casos os
valores gravados continuam visíveis. `resumo_custos_missao` monta, do mesmo
cache, o resumo da página da missão (total, por situação, por militar e por
pernoite).
"""

import logging
from decimal import Decimal

from fcontrol_api.schemas.cegep.missoes import (
    CustoCidadeOut,
    CustoCombinacaoPernoiteOut,
    CustoMilitarOut,
    CustoParcelaOut,
    CustoPernoiteResumoOut,
    CustoRefOut,
    CustoSituacaoOut,
    MissaoCustosOut,
    PernoiteFragMis,
    UserFragMis,
)
from fcontrol_api.services.custos.calculo import GRUPO_CIDADE_PADRAO
from fcontrol_api.services.custos.formato import (
    CacheMissaoV2,
    LinhaV2,
    TotalCombinacaoV2,
    chave_combinacao,
)
from fcontrol_api.services.custos.integridade import (
    AvaliacaoCusto,
    SituacaoCusto,
)

logger = logging.getLogger(__name__)


def vals_de_linhas(linhas: list[LinhaV2]) -> list[dict[str, float]]:
    """Agrega as linhas de um pernoite em `[{'valor', 'qtd'}]` para a tela.

    Diária e meia diária agrupam pela base e somam o fator em `qtd`;
    gratificação agrupa pelo valor e soma 1; o acréscimo do pernoite não
    entra. A ordem é a da primeira ocorrência.
    """
    grupos: dict[tuple[str, Decimal], Decimal] = {}
    for linha in linhas:
        if linha.tipo == 'acrescimo_pernoite':
            continue
        if linha.tipo == 'gratificacao':
            chave, qtd = ('gratificacao', linha.valor), Decimal(1)
        else:
            chave, qtd = ('diaria', linha.base), linha.fator
        grupos[chave] = grupos.get(chave, Decimal(0)) + qtd
    return [
        {'valor': float(valor), 'qtd': float(qtd)}
        for (_, valor), qtd in grupos.items()
    ]


def dias_universais(
    cache: CacheMissaoV2,
) -> tuple[int, Decimal, dict[str, tuple[int, Decimal]]]:
    """Dias e diárias da missão independentes do militar, para o simulador.

    Por pernoite vale o primeiro bloco que não é gratificação, em ordem de
    chave (`dias`, `diarias`); se todas as combinações forem `g`, os `dias`
    do bloco `g` e diárias 0. O total é a soma dos pernoites.
    """
    por_pernoite: dict[str, tuple[int, Decimal]] = {}
    for pid, pernoite in cache.pernoites.items():
        chaves = sorted(pernoite.combinacoes)
        nao_g = [c for c in chaves if not c.endswith('|g')]
        if nao_g:
            bloco = pernoite.combinacoes[nao_g[0]]
            por_pernoite[pid] = (bloco.dias, bloco.diarias)
        elif chaves:
            por_pernoite[pid] = (
                pernoite.combinacoes[chaves[0]].dias,
                Decimal(0),
            )
        else:
            por_pernoite[pid] = (0, Decimal(0))
    total_dias = sum(dias for dias, _ in por_pernoite.values())
    total_diarias = sum((d for _, d in por_pernoite.values()), Decimal(0))
    return total_dias, total_diarias, por_pernoite


def _situacao_da_combinacao(
    avaliacao: AvaliacaoCusto, chave: str
) -> SituacaoCusto:
    if avaliacao.cache is not None and chave not in avaliacao.cache.totais:
        return 'estrutura_invalida'
    return avaliacao.por_combinacao.get(chave, avaliacao.situacao)


def total_combinacao(
    avaliacao: AvaliacaoCusto,
    p_g,
    sit: str,
    *,
    missao_id=None,
    n_doc=None,
) -> tuple[TotalCombinacaoV2 | None, SituacaoCusto]:
    """Total gravado da combinação, em `Decimal`, e a situação dela.

    Devolve `None` quando não há cache utilizável (`estrutura_invalida`),
    com o aviso em log. Quem agrega dinheiro (o cache do comissionamento)
    lê daqui, sem passar por `float`; `totais_combinacao` converte para a
    tela.
    """
    chave = chave_combinacao(p_g, sit)
    situacao = _situacao_da_combinacao(avaliacao, chave)
    cache = avaliacao.cache

    if situacao == 'estrutura_invalida':
        logger.warning(
            'Custo inconsistente na missão id=%s n_doc=%s: combinação %s '
            'ausente ou inválida no cache (disponíveis: %s). '
            'Valores retornados como zero.',
            missao_id,
            n_doc,
            chave,
            list(cache.totais) if cache else [],
        )
        return None, situacao
    if cache is None:
        return None, situacao
    return cache.totais[chave], situacao


def totais_combinacao(
    avaliacao: AvaliacaoCusto,
    p_g,
    sit: str,
    *,
    missao_id=None,
    n_doc=None,
) -> dict:
    """Totais de uma missão para um pg+sit, direto do cache avaliado.

    Parte pura de `custo_missao`: não depende de `pernoites`, `users` nem
    de mais nada da missão. Existe separada porque quem só precisa dos
    agregados (o cache do comissionamento) não tem por que carregar e
    serializar a missão inteira.

    `qtd_ac_missao` conta só o acréscimo da missão (0 ou 1); o dos
    pernoites é somado por `custo_missao`, que os tem em mãos.
    `custo_inconsistente` vale quando a situação da combinação não é `ok`.
    """
    total, situacao = total_combinacao(
        avaliacao, p_g, sit, missao_id=missao_id, n_doc=n_doc
    )

    if total is None:
        dias, diarias, valor, acrescimo = 0, 0.0, 0.0, False
    else:
        dias, diarias = total.dias, float(total.diarias)
        valor = float(total.total)
        # Gratificação não recebe o acréscimo da missão: mesmo que o
        # legado o tenha pago, ele não entra na contagem.
        acrescimo = total.acrescimo_missao > 0 and sit != 'g'

    return {
        'dias': dias,
        'diarias': diarias,
        'valor_total': valor,
        'qtd_ac_missao': 1 if acrescimo else 0,
        'custo_inconsistente': situacao != 'ok',
        'situacao_custo': situacao,
    }


def custo_missao(p_g, sit: str, mis: dict, avaliacao: AvaliacaoCusto) -> dict:
    """Preenche `mis` com os custos de um pg+sit lidos do cache avaliado.

    Totais da missão (`dias`, `diarias`, `valor_total`, `qtd_ac`,
    `custo_inconsistente`, `situacao_custo`) e, em cada pernoite, `gp_cid`
    e `custo` (`subtotal`, `ac_desloc`, `vals`, `dias`). Combinação sem
    cache utilizável zera tudo; pernoite ausente do cache usa os padrões.
    Cache legado (sem linhas por dia) traz `vals` vazio e o subtotal.
    """
    chave = chave_combinacao(p_g, sit)
    totais = totais_combinacao(
        avaliacao,
        p_g,
        sit,
        missao_id=mis.get('id'),
        n_doc=mis.get('n_doc'),
    )
    qtd_ac = totais.pop('qtd_ac_missao')
    zerada = totais['situacao_custo'] == 'estrutura_invalida'
    cache = avaliacao.cache

    for pnt in mis.get('pernoites', []):
        pernoite = cache.pernoites.get(str(pnt['id'])) if cache else None
        bloco = None
        if pernoite is not None and not zerada:
            bloco = pernoite.combinacoes.get(chave)
        pnt['gp_cid'] = pernoite.grupo_cid if pernoite else GRUPO_CIDADE_PADRAO
        if bloco is None:
            pnt['custo'] = {
                'subtotal': 0,
                'ac_desloc': 0,
                'vals': [],
                'dias': 0,
            }
            continue
        # O acréscimo do pernoite é gravado por pernoite, não por
        # militar: grat. representação não o recebe (ver
        # `calculo._combinacao`), então não o exibe nem o conta.
        ac_desloc = 0.0 if sit == 'g' else float(pernoite.acrescimo)
        pnt['custo'] = {
            'subtotal': float(bloco.subtotal),
            'ac_desloc': ac_desloc,
            'vals': vals_de_linhas(bloco.linhas or []),
            'dias': bloco.dias,
        }
        if ac_desloc > 0:
            qtd_ac += 1

    mis.update(totais)
    mis['qtd_ac'] = qtd_ac
    return mis


def _parcelas(linhas: list[LinhaV2]) -> list[CustoParcelaOut]:
    """Agrupa linhas consecutivas de mesmo tipo, valor e referência."""
    grupos: list[list[LinhaV2]] = []
    for linha in linhas:
        anterior = grupos[-1][-1] if grupos else None
        if anterior is not None and (
            anterior.tipo,
            anterior.valor,
            anterior.ref,
        ) == (linha.tipo, linha.valor, linha.ref):
            grupos[-1].append(linha)
        else:
            grupos.append([linha])
    return [
        CustoParcelaOut(
            tipo=grupo[0].tipo,
            qtd=len(grupo),
            valor_unit=float(grupo[0].valor),
            total=float(sum((linha.valor for linha in grupo), Decimal(0))),
            data_ini=grupo[0].data,
            data_fim=grupo[-1].data,
            ref=(
                None
                if grupo[0].ref is None
                else CustoRefOut(
                    tabela=grupo[0].ref.tabela, id=grupo[0].ref.id
                )
            ),
        )
        for grupo in grupos
    ]


def _resumo(
    avaliacao: AvaliacaoCusto,
    users: list[UserFragMis],
    pernoites: list[PernoiteFragMis],
    *,
    congelada: bool,
    missao_id,
) -> MissaoCustosOut:
    cache = avaliacao.cache
    legado = cache is not None and cache.meta.origem == 'legado'
    # O `calculado_em` do legado é o instante da conversão, não do cálculo.
    calculado_em = None if cache is None or legado else cache.meta.calculado_em
    versao_formula = None if cache is None else cache.meta.versao_formula

    combinacoes: dict[str, list[UserFragMis]] = {}
    for uf in users:
        chave = chave_combinacao(uf.p_g, uf.sit)
        combinacoes.setdefault(chave, []).append(uf)
    situacoes = {
        chave: _situacao_da_combinacao(avaliacao, chave)
        for chave in combinacoes
    }

    if avaliacao.situacao == 'estrutura_invalida' or (
        'estrutura_invalida' in situacoes.values()
    ):
        return MissaoCustosOut(
            situacao='estrutura_invalida',
            calculado_em=calculado_em,
            versao_formula=versao_formula,
            congelada=congelada,
            legado=legado,
        )

    # Mesma leitura da aba Pagamentos (`totais_combinacao`); sem cache
    # (missão sem pernoites) a combinação vale zero.
    zero = TotalCombinacaoV2(
        total=Decimal(0),
        dias=0,
        diarias=Decimal(0),
        acrescimo_missao=Decimal(0),
    )
    totais: dict[str, TotalCombinacaoV2] = {}
    for chave, (uf, *_) in combinacoes.items():
        total, _ = total_combinacao(
            avaliacao, uf.p_g, uf.sit, missao_id=missao_id
        )
        totais[chave] = total or zero

    militares = []
    total_geral = Decimal(0)
    for uf in users:
        chave = chave_combinacao(uf.p_g, uf.sit)
        total = totais[chave]
        total_geral += total.total
        militares.append(
            CustoMilitarOut(
                user_id=uf.user_id,
                p_g=uf.p_g,
                nome_guerra=uf.user.nome_guerra,
                sit=uf.sit,
                chave=chave,
                situacao=situacoes[chave],
                total=float(total.total),
                dias=total.dias,
                diarias=float(total.diarias),
                acrescimo_missao=float(total.acrescimo_missao),
            )
        )

    por_situacao = []
    for sit in ('c', 'd', 'g'):
        grupo = [
            totais[chave_combinacao(uf.p_g, uf.sit)]
            for uf in users
            if uf.sit == sit
        ]
        if grupo:
            por_situacao.append(
                CustoSituacaoOut(
                    sit=sit,
                    qtd=len(grupo),
                    total=float(sum((t.total for t in grupo), Decimal(0))),
                    acrescimo=float(
                        sum((t.acrescimo_missao for t in grupo), Decimal(0))
                    ),
                )
            )

    # Os pernoites são os do cache (o que foi somado no total); a cidade
    # vem dos pernoites atuais da missão, pelo código gravado.
    cidades = {p.cidade.codigo: p.cidade for p in pernoites}
    resumo_pernoites = []
    gravados = sorted(
        cache.pernoites.items() if cache else [],
        key=lambda item: (item[1].data_ini, item[1].data_fim, int(item[0])),
    )
    for pid, pernoite in gravados:
        blocos = []
        total_pernoite = Decimal(0)
        for chave, grupo in combinacoes.items():
            bloco = pernoite.combinacoes[chave]
            datas = [
                linha.data
                for linha in bloco.linhas or []
                if linha.data is not None
            ]
            total_pernoite += bloco.subtotal * len(grupo)
            blocos.append(
                CustoCombinacaoPernoiteOut(
                    chave=chave,
                    p_g=grupo[0].p_g,
                    sit=grupo[0].sit,
                    qtd=len(grupo),
                    subtotal=float(bloco.subtotal),
                    total=float(bloco.subtotal * len(grupo)),
                    dias=bloco.dias,
                    diarias=float(bloco.diarias),
                    dia_ini=min(datas, default=None),
                    dia_fim=max(datas, default=None),
                    parcelas=_parcelas(bloco.linhas or []),
                )
            )
        cidade = cidades.get(pernoite.cidade)
        resumo_pernoites.append(
            CustoPernoiteResumoOut(
                id=int(pid),
                cidade=(
                    None
                    if cidade is None
                    else CustoCidadeOut(nome=cidade.nome, uf=cidade.uf)
                ),
                data_ini=pernoite.data_ini,
                data_fim=pernoite.data_fim,
                grupo_cid=pernoite.grupo_cid,
                acrescimo=float(pernoite.acrescimo),
                total=float(total_pernoite),
                combinacoes=blocos,
            )
        )

    return MissaoCustosOut(
        situacao=avaliacao.situacao,
        calculado_em=calculado_em,
        versao_formula=versao_formula,
        congelada=congelada,
        legado=legado,
        total=float(total_geral),
        por_situacao=por_situacao,
        militares=militares,
        pernoites=resumo_pernoites,
    )


def resumo_custos_missao(
    avaliacao: AvaliacaoCusto,
    users: list[UserFragMis],
    pernoites: list[PernoiteFragMis],
    *,
    congelada: bool,
    missao_id=None,
) -> MissaoCustosOut:
    """Resumo do custo gravado da missão para a página da missão.

    Função pura sobre o cache já avaliado: total, por situação (c, d, g),
    por militar (na ordem de `users`) e por pernoite, com as combinações
    dos militares atuais e as parcelas da memória por dia. Nada é
    recalculado. O total do militar é o de `total_combinacao`, o mesmo da
    aba Pagamentos; o do pernoite soma subtotal × militares de cada
    combinação, e o acréscimo do pernoite já está nos subtotais.

    `estrutura_invalida` (geral ou de qualquer combinação) sai sem
    valores. Nunca levanta: falha inesperada vira `estrutura_invalida`,
    registrada em log, para não derrubar a leitura da missão.
    """
    try:
        return _resumo(
            avaliacao,
            users,
            pernoites,
            congelada=congelada,
            missao_id=missao_id,
        )
    # Amplo de propósito: o resumo vai no GET único da página, e uma
    # falha aqui não pode derrubar a missão inteira. O erro fica no log.
    except Exception:
        logger.exception(
            'Resumo de custos da missão id=%s não montado; '
            'exibido como estrutura inválida.',
            missao_id,
        )
        return MissaoCustosOut(
            situacao='estrutura_invalida', congelada=congelada
        )
