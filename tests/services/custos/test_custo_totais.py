"""Testes de `totais_combinacao` — parte pura da leitura do cache v2.

Existe para que o cache do comissionamento leia os agregados sem carregar
e serializar a missão inteira. O risco que estes testes cobrem é os dois
caminhos divergirem com o tempo: `custo_missao` é quem alimenta as telas,
`totais_combinacao` é quem alimenta o dinheiro acumulado do comissionamento
— os dois têm de concordar sempre.
"""

import pytest

from fcontrol_api.services.custos.leitura import (
    custo_missao,
    totais_combinacao,
)
from tests.services.custos.helpers import avaliar, calcular, missao, pnt

AGREGADOS = ('dias', 'diarias', 'valor_total')
USERS = [('cp', 'c'), ('cb', 'g')]


@pytest.fixture
def pernoites():
    return [pnt(1, '2026-10-10', '2026-10-13', acrec=True)]


@pytest.fixture
def custos(caches, pernoites):
    return calcular(pernoites, USERS, acrec_desloc=True)


@pytest.mark.parametrize(
    ('p_g', 'sit'),
    [
        ('cp', 'c'),  # combinação presente
        ('cb', 'g'),  # outra combinação presente
        ('br', 'c'),  # ausente do cache -> zerado + inconsistente
    ],
)
def test_concorda_com_custo_missao_nos_agregados(custos, pernoites, p_g, sit):
    """Os dois caminhos leem o mesmo cache e chegam ao mesmo total."""
    avaliacao = avaliar(custos, pernoites, USERS, acrec_desloc=True)

    pela_missao = custo_missao(p_g, sit, missao(pernoites), avaliacao)
    pelos_totais = totais_combinacao(avaliacao, p_g, sit)

    for campo in AGREGADOS:
        assert pelos_totais[campo] == pela_missao[campo]
    assert (
        pelos_totais['custo_inconsistente']
        == pela_missao['custo_inconsistente']
    )
    assert pelos_totais['situacao_custo'] == pela_missao['situacao_custo']


def test_tipos_e_valores_da_combinacao(custos, pernoites):
    avaliacao = avaliar(custos, pernoites, USERS, acrec_desloc=True)

    comissionado = totais_combinacao(avaliacao, 'cp', 'c')

    assert comissionado == {
        'dias': 3,
        'diarias': 3.0,
        'valor_total': 3 * 425 + 95 + 95,
        'qtd_ac_missao': 1,
        'custo_inconsistente': False,
        'situacao_custo': 'ok',
    }
    assert isinstance(comissionado['diarias'], float)
    assert isinstance(comissionado['valor_total'], float)


def test_gratificacao_nao_conta_acrescimo_da_missao(custos, pernoites):
    avaliacao = avaliar(custos, pernoites, USERS, acrec_desloc=True)

    gratificado = totais_combinacao(avaliacao, 'cb', 'g')

    assert gratificado['qtd_ac_missao'] == 0
    assert gratificado['diarias'] == 0


def test_cache_vazio_sem_pernoites_nao_sinaliza():
    """Missão sem pernoites não tem custo a materializar — é esperado."""
    totais = totais_combinacao(avaliar({}, []), 'cp', 'c')

    assert totais['custo_inconsistente'] is False
    assert totais['situacao_custo'] == 'ok'
    assert all(totais[c] == 0 for c in AGREGADOS)
    assert totais['qtd_ac_missao'] == 0


@pytest.mark.parametrize('vazio', [{}, None])
def test_cache_vazio_com_pernoites_sinaliza(vazio, pernoites):
    """Recálculo pendente: zera os valores e levanta a bandeira.

    Regra de segurança do domínio: melhor sinalizar do que devolver
    dinheiro errado em silêncio.
    """
    totais = totais_combinacao(avaliar(vazio, pernoites), 'cp', 'c')

    assert totais['custo_inconsistente'] is True
    assert totais['situacao_custo'] == 'estrutura_invalida'
    assert all(totais[c] == 0 for c in AGREGADOS)


def test_combinacao_ausente_zera_tudo(custos, pernoites):
    """Combinação que o cache não tem: v2 não herda dias da missão."""
    avaliacao = avaliar(custos, pernoites, USERS, acrec_desloc=True)

    totais = totais_combinacao(avaliacao, 'br', 'c')

    assert totais['custo_inconsistente'] is True
    assert all(totais[c] == 0 for c in AGREGADOS)
    assert totais['qtd_ac_missao'] == 0


def test_qtd_ac_missao_so_conta_o_acrescimo_da_missao(custos, pernoites):
    """O dos pernoites é somado por `custo_missao`, que os tem em mãos.

    O cache traz acréscimo na missão E no pernoite: `totais_combinacao`
    conta 1, `custo_missao` conta 2.
    """
    avaliacao = avaliar(custos, pernoites, USERS, acrec_desloc=True)

    assert totais_combinacao(avaliacao, 'cp', 'c')['qtd_ac_missao'] == 1
    mis = custo_missao('cp', 'c', missao(pernoites), avaliacao)
    assert mis['qtd_ac'] == 2
