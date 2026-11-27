"""Leitura do cache de custos para o frontend.

`custo_missao` e `totais_combinacao` leem o `CacheMissaoV2` já avaliado por
`integridade.avaliar_cache` e montam a estrutura consumida pelas telas. Não
recalculam nada: combinação sem cache utilizável (`estrutura_invalida`)
retorna zerada, registra em log e sinaliza `custo_inconsistente` em vez de
produzir dinheiro errado silenciosamente. Qualquer situação diferente de
`ok` (inclusive `formula_anterior`) liga o aviso; nos demais casos os
valores gravados continuam visíveis.
"""

import logging
from decimal import Decimal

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
