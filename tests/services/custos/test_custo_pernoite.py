"""Custo de um pernoite no cache v2 (linhas por dia de uma combinação)."""

from decimal import Decimal

from fcontrol_api.models.shared.posto_grad import Soldo
from tests.services.custos.helpers import CACHES, calcular, pnt


def comb_unica(cache, chave):
    return cache['pernoites']['1']['combinacoes'][chave]


def test_diaria_3_dias_sem_meia_sem_acrescimo(caches):
    """
    3 dias (01 a 03/02), diária normal, sem meia, sem acréscimo.

    Grupo PG 3, Grupo Cidade 3: R$ 335,00/dia
    Dias 1 e 2 = completas, dia 3 = último (não conta sem meia)
    Esperado: 2 * 335 = R$ 670,00
    """
    cache = calcular(
        [pnt(1, '2026-02-01', '2026-02-03', cidade=9999999)], [('cp', 'c')]
    )
    comb = comb_unica(cache, 'cp|c')

    assert comb['subtotal'] == '670.00'
    assert comb['dias'] == 2
    assert comb['diarias'] == '2.0'
    assert cache['pernoites']['1']['acrescimo'] == '0.00'
    assert [(linha['data'], linha['base']) for linha in comb['linhas']] == [
        ('2026-02-01', '335.00'),
        ('2026-02-02', '335.00'),
    ]


def test_diaria_3_dias_com_meia_com_acrescimo(caches):
    """
    3 dias (01 a 03/02), com meia-diária, com acréscimo.

    Grupo PG 3, Grupo Cidade 1: R$ 425,00/dia
    Esperado: 2*425 + 0.5*425 + 95 = R$ 1.157,50
    """
    cache = calcular(
        [pnt(1, '2026-02-01', '2026-02-03', meia=True, acrec=True)],
        [('cp', 'c')],
    )
    comb = comb_unica(cache, 'cp|c')

    assert comb['subtotal'] == '1157.50'
    assert comb['dias'] == 3
    assert comb['diarias'] == '2.5'
    assert cache['pernoites']['1']['acrescimo'] == '95.00'
    assert [linha['tipo'] for linha in comb['linhas']] == [
        'diaria',
        'diaria',
        'meia_diaria',
        'acrescimo_pernoite',
    ]
    meia = comb['linhas'][2]
    assert (meia['base'], meia['fator'], meia['valor']) == (
        '425.00',
        '0.5',
        '212.50',
    )
    acrescimo = comb['linhas'][3]
    assert acrescimo['data'] is None
    assert acrescimo['ref'] is None
    assert acrescimo['valor'] == '95.00'


def test_gratificacao_5_dias(caches):
    """
    5 dias (01 a 05/02), gratificação (sit='g').

    Capitão (cp): soldo R$ 9.976,00
    Esperado: 5 * (9976 * 0.02) = R$ 997,60
    """
    cache = calcular([pnt(1, '2026-02-01', '2026-02-05')], [('cp', 'g')])
    comb = comb_unica(cache, 'cp|g')

    # _q(9976.00 * 0.02) = 199.52 por dia; sem o drift binário do float.
    assert Decimal(comb['subtotal']) == Decimal('997.60')
    assert comb['dias'] == 5
    assert comb['diarias'] == '0.0'
    assert cache['pernoites']['1']['acrescimo'] == '0.00'
    assert {linha['valor'] for linha in comb['linhas']} == {'199.52'}
    assert {linha['fator'] for linha in comb['linhas']} == {'0.02'}


def test_gratificacao_round_half_up(caches):
    """Gratificação com soldo cujo 2% cai em fração de centavo .xx5.

    Soldo R$ 5.209,37 -> 2% = 104,1874 por dia. Quantizado a centavos com
    ROUND_HALF_UP = 104,19. Para 2 dias: 208,38. Garante que o motor
    arredonda (e não trunca nem acumula em float).
    """
    soldo = Soldo(
        pg='cp',
        valor=Decimal('5209.37'),
        data_inicio=CACHES['soldos']['cp'][0].data_inicio,
        data_fim=None,
    )
    soldo.id = 99
    CACHES['soldos']['cp'] = [soldo]

    cache = calcular([pnt(1, '2026-02-01', '2026-02-02')], [('cp', 'g')])
    comb = comb_unica(cache, 'cp|g')

    assert [linha['valor'] for linha in comb['linhas']] == ['104.19'] * 2
    assert comb['subtotal'] == '208.38'
    assert comb['dias'] == 2
    assert comb['linhas'][0]['ref'] == {'tabela': 'soldo', 'id': 99}


def test_diaria_1_dia_sem_meia(caches):
    """1 dia (01/02), sem meia-diária: é o último dia, nenhuma diária."""
    cache = calcular([pnt(1, '2026-02-01', '2026-02-01')], [('cp', 'c')])
    comb = comb_unica(cache, 'cp|c')

    assert comb['subtotal'] == '0.00'
    assert comb['dias'] == 0
    assert comb['linhas'] == []


def test_diaria_1_dia_com_meia(caches):
    """1 dia (01/02), grupo cidade 3: 335 * 0.5 = R$ 167,50."""
    cache = calcular(
        [pnt(1, '2026-02-01', '2026-02-01', meia=True, cidade=9999999)],
        [('cp', 'c')],
    )
    comb = comb_unica(cache, 'cp|c')

    assert comb['subtotal'] == '167.50'
    assert comb['dias'] == 1
    assert comb['diarias'] == '0.5'


def test_praca_grupo_cidade_3(caches):
    """Praça (cb, grupo 4) em cidade grupo 3: 1 * 280 (dia 2 é o último)."""
    cache = calcular(
        [pnt(1, '2026-02-01', '2026-02-02', cidade=9999999)], [('cb', 'c')]
    )
    comb = comb_unica(cache, 'cb|c')

    assert comb['subtotal'] == '280.00'
    assert comb['dias'] == 1
    assert comb['grupo_pg'] == 4


def test_ref_da_linha_aponta_para_a_diaria_vigente(caches):
    cache = calcular(
        [pnt(1, '2026-02-01', '2026-02-02', cidade=9999999)], [('cp', 'c')]
    )
    [linha] = comb_unica(cache, 'cp|c')['linhas']
    esperado = CACHES['valores'][(3, 3)][0]
    assert linha['ref'] == {'tabela': 'diaria', 'id': esperado.id}
