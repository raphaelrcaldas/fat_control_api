"""Leitura v2: cache legado vivo, `vals` e dias universais."""

from datetime import date
from decimal import Decimal

from fcontrol_api.schemas.cegep.custos import (
    CustoFragMisInput,
    CustoUserFragInput,
)
from fcontrol_api.services.custos.formato import (
    CacheMissaoV2,
    LinhaV2,
    RefV2,
)
from fcontrol_api.services.custos.legado import hash_v1
from fcontrol_api.services.custos.leitura import (
    custo_missao,
    dias_universais,
    totais_combinacao,
    vals_de_linhas,
)
from tests.services.custos.helpers import avaliar, calcular, missao, pnt


def _v1_multilinha(pernoites):
    """Cache v1 de uma missão com acréscimo e dois pernoites.

    Pernoite 812 (10 a 12/10, São Paulo): 2 diárias de 425. Pernoite 813
    (12 a 13/10, São Paulo): 1 diária + meia diária (1,5 × 425) mais o
    acréscimo de R$ 95 do pernoite. A missão ainda soma R$ 95 de acréscimo.
    """
    frag = CustoFragMisInput(acrec_desloc=True)
    users = [CustoUserFragInput(p_g='cp', sit='c')]
    return {
        '_input_hash': hash_v1(frag, users, pernoites),
        'acrec_desloc_missao': 95,
        'pernoite_812': {
            'ac_desloc': 0,
            'dias': 2,
            'grupo_cid': 1,
            'pg_cp_sit_c': {
                'diarias': 2,
                'dias': 2,
                'grupo_pg': 3,
                'referencia_ausente': False,
                'subtotal': 850.0,
                'vals': [{'qtd': 2, 'valor': 425.0}],
            },
        },
        'pernoite_813': {
            'ac_desloc': 95,
            'dias': 2,
            'grupo_cid': 1,
            'pg_cp_sit_c': {
                'diarias': 1.5,
                'dias': 2,
                'grupo_pg': 3,
                'referencia_ausente': False,
                'subtotal': 732.5,
                'vals': [{'qtd': 1.5, 'valor': 425.0}],
            },
        },
        'totais_pg_sit': {
            'pg_cp_sit_c': {
                'diarias': 3.5,
                'dias': 4,
                'referencia_ausente': False,
                'total_valor': 1677.5,
            },
        },
        'total_diarias': 3.5,
        'total_dias': 4,
    }


PERNOITES_V1 = [
    pnt(812, '2026-10-10', '2026-10-12'),
    pnt(813, '2026-10-12', '2026-10-13', meia=True, acrec=True),
]


def test_leitura_v1_viva_vira_formula_anterior():
    """Cache v1 lido antes do script de deploy: valores antigos e aviso.

    A tela mostra o valor da fórmula anterior (sem 500 nem zero), com a
    situação `formula_anterior` e o alerta de custo inconsistente ligado.
    """
    custos = _v1_multilinha(PERNOITES_V1)
    avaliacao = avaliar(custos, PERNOITES_V1, acrec_desloc=True)
    mis = missao(PERNOITES_V1)

    resultado = custo_missao('cp', 'c', mis, avaliacao)

    assert resultado['valor_total'] == 1677.5
    assert resultado['dias'] == 4
    assert resultado['diarias'] == 3.5
    assert resultado['situacao_custo'] == 'formula_anterior'
    assert resultado['custo_inconsistente'] is True
    assert resultado['qtd_ac'] == 2  # missão + pernoite 813
    p812, p813 = resultado['pernoites']
    assert p812['gp_cid'] == p813['gp_cid'] == 1
    # o v1 não guardava as linhas por dia: sem `vals`, só o subtotal
    assert p812['custo'] == {
        'subtotal': 850.0,
        'ac_desloc': 0.0,
        'vals': [],
        'dias': 2,
    }
    assert p813['custo'] == {
        'subtotal': 732.5,
        'ac_desloc': 95.0,
        'vals': [],
        'dias': 2,
    }

    totais = totais_combinacao(avaliacao, 'cp', 'c')
    assert totais['valor_total'] == 1677.5
    assert totais['situacao_custo'] == 'formula_anterior'
    assert totais['custo_inconsistente'] is True


def test_leitura_v1_congelada_e_ok():
    """Missão de comissionamento fechado fica na fórmula em que foi paga."""
    custos = _v1_multilinha(PERNOITES_V1)
    avaliacao = avaliar(
        custos, PERNOITES_V1, acrec_desloc=True, congelada=True
    )

    resultado = custo_missao('cp', 'c', missao(PERNOITES_V1), avaliacao)

    assert resultado['valor_total'] == 1677.5
    assert resultado['situacao_custo'] == 'ok'
    assert resultado['custo_inconsistente'] is False


def _linha(tipo, base, dia, fator):
    ref = RefV2(tabela='soldo' if tipo == 'gratificacao' else 'diaria', id=1)
    base = Decimal(base)
    return LinhaV2(
        data=dia,
        tipo=tipo,
        base=base,
        fator=Decimal(fator),
        valor=(base * Decimal(fator)).quantize(Decimal('0.01')),
        ref=ref,
    )


def test_vals_agrupa_diaria_e_meia_diaria_por_base():
    linhas = [
        _linha('diaria', '425', date(2026, 10, 10), '1'),
        _linha('diaria', '380', date(2026, 10, 11), '1'),
        _linha('diaria', '425', date(2026, 10, 12), '1'),
        _linha('meia_diaria', '425', date(2026, 10, 13), '0.5'),
        _linha('diaria', '380', date(2026, 10, 14), '1'),
    ]

    assert vals_de_linhas(linhas) == [
        {'valor': 425.0, 'qtd': 2.5},
        {'valor': 380.0, 'qtd': 2.0},
    ]


def test_vals_ordem_e_a_da_primeira_ocorrencia():
    linhas = [
        _linha('diaria', '380', date(2026, 10, 10), '1'),
        _linha('diaria', '425', date(2026, 10, 11), '1'),
        _linha('diaria', '380', date(2026, 10, 12), '1'),
    ]

    assert [v['valor'] for v in vals_de_linhas(linhas)] == [380.0, 425.0]


def test_vals_gratificacao_agrupa_por_valor_e_soma_um():
    linhas = [
        _linha('gratificacao', '9976', date(2026, 10, 10), '0.02'),
        _linha('gratificacao', '9976', date(2026, 10, 11), '0.02'),
        _linha('gratificacao', '5000', date(2026, 10, 12), '0.02'),
    ]

    assert vals_de_linhas(linhas) == [
        {'valor': 199.52, 'qtd': 2.0},
        {'valor': 100.0, 'qtd': 1.0},
    ]


def test_vals_ignora_acrescimo_de_pernoite():
    acrescimo = LinhaV2(
        data=None,
        tipo='acrescimo_pernoite',
        base=Decimal('95.00'),
        fator=Decimal('1'),
        valor=Decimal('95.00'),
        ref=None,
    )
    linhas = [_linha('diaria', '425', date(2026, 10, 10), '1'), acrescimo]

    assert vals_de_linhas(linhas) == [{'valor': 425.0, 'qtd': 1.0}]
    assert vals_de_linhas([acrescimo]) == []
    assert vals_de_linhas([]) == []


def test_vals_de_cache_real_com_meia_diaria_e_acrescimo(caches):
    pernoites = [pnt(1, '2026-10-10', '2026-10-13', meia=True, acrec=True)]
    custos = calcular(pernoites, [('cp', 'c')])
    cache = CacheMissaoV2.model_validate(custos)

    linhas = cache.pernoites['1'].combinacoes['cp|c'].linhas

    assert vals_de_linhas(linhas) == [{'valor': 425.0, 'qtd': 3.5}]


def _cache(caches, pernoites, users):
    return CacheMissaoV2.model_validate(calcular(pernoites, users))


def test_dias_universais_usa_o_primeiro_bloco_nao_g(caches):
    pernoites = [
        pnt(1, '2026-10-10', '2026-10-13'),
        pnt(2, '2026-10-13', '2026-10-14', meia=True),
    ]
    cache = _cache(caches, pernoites, [('cb', 'g'), ('cp', 'c'), ('cb', 'd')])

    total_dias, total_diarias, por_pernoite = dias_universais(cache)

    assert por_pernoite == {
        '1': (3, Decimal('3.0')),
        '2': (2, Decimal('1.5')),
    }
    assert total_dias == 5
    assert total_diarias == Decimal('4.5')
    assert isinstance(total_dias, int)


def test_dias_universais_so_gratificacao_usa_dias_do_bloco_g(caches):
    pernoites = [pnt(1, '2026-10-10', '2026-10-13')]
    cache = _cache(caches, pernoites, [('cp', 'g')])

    total_dias, total_diarias, por_pernoite = dias_universais(cache)

    assert por_pernoite == {'1': (4, Decimal('0'))}
    assert total_dias == 4
    assert total_diarias == Decimal('0')


def test_dias_universais_sem_pernoites(caches):
    cache = _cache(caches, [], [('cp', 'c')])

    assert dias_universais(cache) == (0, Decimal('0'), {})
