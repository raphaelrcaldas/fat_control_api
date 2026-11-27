"""Conversão do cache v1 para o formato v2 (`legado.converter_legado`)."""

from copy import deepcopy
from datetime import date, datetime
from decimal import Decimal

import pytest

from fcontrol_api.schemas.cegep.custos import (
    CustoFragMisInput,
    CustoPernoiteInput,
    CustoUserFragInput,
)
from fcontrol_api.services.custos import gerar_hash_custos
from fcontrol_api.services.custos.formato import CacheMissaoV2
from fcontrol_api.services.custos.historico import totais_resumo
from fcontrol_api.services.custos.legado import (
    ConversaoInvalida,
    converter_legado,
    hash_v1,
)
from tests.services.custos.helpers import pnt

# Cache gerado pelo `calculo.py` da v1 (master): missão com acréscimo,
# pernoite 812 com acréscimo, pernoite 813 com meia diária, e os militares
# 3s comissionado, 3s grat. de representação e cb em diária.
V1_COMPLETO = {
    '_input_hash': (
        'a2e359428110c56462877aa599214b70512f869635da80aaa959c4b02d8ff564'
    ),
    'acrec_desloc_missao': 95,
    'pernoite_812': {
        'ac_desloc': 95,
        'dias': 2,
        'grupo_cid': 1,
        'pg_3s_sit_c': {
            'diarias': 2,
            'dias': 2,
            'grupo_pg': 3,
            'referencia_ausente': False,
            'subtotal': 945.0,
            'vals': [{'qtd': 2, 'valor': 425.0}],
        },
        'pg_3s_sit_g': {
            'diarias': 0,
            'dias': 3,
            'grupo_pg': 3,
            'referencia_ausente': False,
            'subtotal': 250.62,
            'vals': [{'qtd': 3, 'valor': 83.54}],
        },
        'pg_cb_sit_d': {
            'diarias': 2,
            'dias': 2,
            'grupo_pg': 4,
            'referencia_ausente': False,
            'subtotal': 805.0,
            'vals': [{'qtd': 2, 'valor': 355.0}],
        },
    },
    'pernoite_813': {
        'ac_desloc': 0,
        'dias': 3,
        'grupo_cid': 1,
        'pg_3s_sit_c': {
            'diarias': 2.5,
            'dias': 3,
            'grupo_pg': 3,
            'referencia_ausente': False,
            'subtotal': 1062.5,
            'vals': [{'qtd': 2.5, 'valor': 425.0}],
        },
        'pg_3s_sit_g': {
            'diarias': 0,
            'dias': 2,
            'grupo_pg': 3,
            'referencia_ausente': False,
            'subtotal': 167.08,
            'vals': [{'qtd': 2, 'valor': 83.54}],
        },
        'pg_cb_sit_d': {
            'diarias': 2.5,
            'dias': 3,
            'grupo_pg': 4,
            'referencia_ausente': False,
            'subtotal': 887.5,
            'vals': [{'qtd': 2.5, 'valor': 355.0}],
        },
    },
    'totais_pg_sit': {
        'pg_3s_sit_c': {
            'diarias': 4.5,
            'dias': 5,
            'referencia_ausente': False,
            'total_valor': 2102.5,
        },
        'pg_3s_sit_g': {
            'diarias': 0,
            'dias': 5,
            'referencia_ausente': False,
            'total_valor': 417.7,
        },
        'pg_cb_sit_d': {
            'diarias': 4.5,
            'dias': 5,
            'referencia_ausente': False,
            'total_valor': 1787.5,
        },
    },
    'total_diarias': 4.5,
    'total_dias': 5,
}

# Registro real da base de desenvolvimento (missão 486): anterior aos campos
# `dias`/`diarias`/`referencia_ausente` por combinação, e a gratificação
# (2s|g) recebeu o acréscimo de R$ 95 no total.
V1_SEM_DIAS = {
    'total_dias': 1,
    '_input_hash': (
        '9049138512a7768d2c1433c916ab2a0db5d05db2e65a0aa2148e8a0a5e0709cc'
    ),
    'pernoite_921': {
        'dias': 1,
        'ac_desloc': 0,
        'grupo_cid': 2,
        'pg_2s_sit_c': {
            'vals': [{'qtd': 0.5, 'valor': 380.0}],
            'grupo_pg': 3,
            'subtotal': 190.0,
        },
        'pg_2s_sit_g': {
            'vals': [{'qtd': 1, 'valor': 104.18}],
            'grupo_pg': 3,
            'subtotal': 104.18,
        },
        'pg_cp_sit_c': {
            'vals': [{'qtd': 0.5, 'valor': 380.0}],
            'grupo_pg': 3,
            'subtotal': 190.0,
        },
    },
    'totais_pg_sit': {
        'pg_2s_sit_c': {'total_valor': 285.0},
        'pg_2s_sit_g': {'total_valor': 199.18},
        'pg_cp_sit_c': {'total_valor': 285.0},
    },
    'total_diarias': 0.5,
    'acrec_desloc_missao': 95,
}


def _usuarios(*pares):
    return [CustoUserFragInput(p_g=pg, sit=sit) for pg, sit in pares]


@pytest.fixture
def completo():
    return (
        deepcopy(V1_COMPLETO),
        CustoFragMisInput(acrec_desloc=True),
        _usuarios(('3s', 'c'), ('3s', 'g'), ('cb', 'd')),
        [
            pnt(812, '2026-10-10', '2026-10-12', acrec=True),
            pnt(813, '2026-10-12', '2026-10-14', meia=True),
        ],
    )


@pytest.fixture
def sem_dias():
    return (
        deepcopy(V1_SEM_DIAS),
        CustoFragMisInput(acrec_desloc=True),
        _usuarios(('2s', 'c'), ('2s', 'g'), ('cp', 'c')),
        [
            CustoPernoiteInput(
                id=921,
                data_ini=date(2026, 3, 30),
                data_fim=date(2026, 3, 30),
                meia_diaria=True,
                acrec_desloc=False,
                cidade_codigo=5002704,
            )
        ],
    )


def test_hash_v1_reproduz_o_hash_gravado_pela_v1(completo, sem_dias):
    for custos, frag, users, pernoites in (completo, sem_dias):
        assert hash_v1(frag, users, pernoites) == custos['_input_hash']
        assert hash_v1(frag, users, pernoites) != gerar_hash_custos(
            frag, users, pernoites
        )


def test_hash_v1_ignora_afast_e_regres(completo):
    _, frag, users, pernoites = completo
    com_datas = CustoFragMisInput(
        acrec_desloc=True,
        afast=datetime(2026, 10, 10, 8),
        regres=datetime(2026, 10, 14, 18),
    )
    assert hash_v1(com_datas, users, pernoites) == hash_v1(
        frag, users, pernoites
    )
    assert gerar_hash_custos(com_datas, users, pernoites) != gerar_hash_custos(
        frag, users, pernoites
    )


def test_converte_cache_gerado_pela_v1(completo):
    custos, frag, users, pernoites = completo

    cache, hash_confere = converter_legado(custos, frag, users, pernoites)

    assert hash_confere is True
    assert cache.meta.versao_formula == 1
    assert cache.meta.origem == 'legado'
    assert cache.meta.input_hash == gerar_hash_custos(frag, users, pernoites)
    assert set(cache.pernoites) == {'812', '813'}
    p812 = cache.pernoites['812']
    assert p812.cidade == 3550308
    assert p812.grupo_cid == 1
    assert p812.grupo_cid_padrao is None
    assert p812.acrescimo == Decimal('95.00')
    assert cache.pernoites['813'].acrescimo == Decimal('0.00')
    assert cache.pernoites['813'].meia_diaria is True
    comb = p812.combinacoes['3s|c']
    assert comb.linhas is None
    assert (comb.grupo_pg, comb.subtotal, comb.dias, comb.diarias) == (
        3,
        Decimal('945.00'),
        2,
        Decimal('2.0'),
    )
    assert cache.pernoites['813'].combinacoes['3s|g'].dias == 2
    # O formato aceita o que a conversão produziu.
    assert CacheMissaoV2.model_validate(cache.dump()) == cache


def test_totais_preservam_valor_dias_e_acrescimo_da_missao(completo):
    cache, _ = converter_legado(*completo)

    c = cache.totais['3s|c']
    assert (c.total, c.dias, c.diarias, c.acrescimo_missao) == (
        Decimal('2102.50'),
        5,
        Decimal('4.5'),
        Decimal('95.00'),
    )
    # Gratificação não recebe o acréscimo da missão.
    g = cache.totais['3s|g']
    assert (g.total, g.acrescimo_missao) == (Decimal('417.70'), 0)
    assert cache.totais['cb|d'].acrescimo_missao == Decimal('95.00')


def test_legado_sem_dias_preserva_total_dias_da_missao(sem_dias):
    """FI-1: combinação sem `dias` herda o do pernoite e do total_dias."""
    cache, hash_confere = converter_legado(*sem_dias)

    assert hash_confere is True
    assert cache.pernoites['921'].grupo_cid == 2
    for chave in ('2s|c', '2s|g', 'cp|c'):
        assert cache.pernoites['921'].combinacoes[chave].dias == 1
        assert cache.totais[chave].dias == 1
        assert cache.totais[chave].diarias == Decimal('0.5')


def test_legado_grat_com_95_preserva_total_e_absorve_diferenca(sem_dias):
    cache, _ = converter_legado(*sem_dias)

    g = cache.totais['2s|g']
    assert g.total == Decimal('199.18')
    assert g.acrescimo_missao == Decimal('95.00')
    assert cache.pernoites['921'].combinacoes['2s|g'].subtotal == Decimal(
        '104.18'
    )
    assert cache.totais['2s|c'].total == Decimal('285.00')


@pytest.mark.parametrize(
    ('campo', 'valor'),
    [
        ('total_dias', 1),
        ('total_dias', 1.0),
        ('total_dias', '1.0'),
        ('total_dias', 1.5),
        ('total_dias', -1),
        ('total_dias', 'abc'),
        ('total_dias', None),
        ('total_diarias', 0.5),
        ('total_diarias', '0.5'),
        ('total_diarias', 0.55),
        ('total_diarias', '0.25'),
        ('total_diarias', -0.5),
        ('total_diarias', 'x'),
    ],
)
def test_conversao_e_historico_concordam_sobre_dias_e_diarias(
    sem_dias, campo, valor
):
    """A tela (conversão) e o histórico leem o v1 pela mesma validação:
    ou os dois aceitam, com os mesmos números, ou os dois rejeitam."""
    custos, *resto = sem_dias
    custos[campo] = valor

    try:
        cache, _ = converter_legado(custos, *resto)
    except ConversaoInvalida:
        cache = None
    _, resumo = totais_resumo(custos)

    if cache is None:
        assert resumo == {}
        return
    assert set(resumo) == set(cache.totais)
    for chave, total in cache.totais.items():
        assert resumo[chave]['dias'] == total.dias
        assert resumo[chave]['diarias'] == str(total.diarias)
        assert resumo[chave]['total'] == str(total.total)


def test_dias_em_texto_inteiro_valem_nos_dois_lados(sem_dias):
    custos, *resto = sem_dias
    custos['total_dias'] = '1.0'

    cache, _ = converter_legado(custos, *resto)

    assert cache.totais['cp|c'].dias == 1
    assert totais_resumo(custos)[1]['cp|c']['dias'] == 1


def test_dias_fracionados_sao_invalidos_nos_dois_lados(sem_dias):
    custos, *resto = sem_dias
    custos['total_dias'] = 1.5

    with pytest.raises(ConversaoInvalida):
        converter_legado(custos, *resto)
    assert totais_resumo(custos)[1] == {}


def test_pernoite_sem_grupo_cid_usa_o_padrao_3(sem_dias):
    custos, *resto = sem_dias
    custos['pernoite_921'].pop('grupo_cid')

    cache, _ = converter_legado(custos, *resto)

    assert cache.pernoites['921'].grupo_cid == 3


def test_missao_sem_pernoites_zera_totais_mesmo_com_acrescimo():
    custos = {
        'totais_pg_sit': {},
        'total_dias': 0,
        'total_diarias': 0,
        'acrec_desloc_missao': 95,
    }
    users = _usuarios(('cp', 'c'), ('cp', 'g'))

    cache, hash_confere = converter_legado(
        custos, CustoFragMisInput(acrec_desloc=True), users, []
    )

    assert hash_confere is True  # v1 sem hash
    assert cache.pernoites == {}
    assert set(cache.totais) == {'cp|c', 'cp|g'}
    for total in cache.totais.values():
        assert (total.total, total.dias, total.diarias) == (0, 0, 0)
        assert total.acrescimo_missao == 0


def test_hash_v1_divergente_marca_hash_nao_confere(completo):
    custos, frag, users, pernoites = completo
    custos['_input_hash'] = '0' * 64

    _, hash_confere = converter_legado(custos, frag, users, pernoites)

    assert hash_confere is False


def test_hash_v1_confere_apos_editar_a_missao(completo):
    custos, frag, users, _ = completo
    editados = [
        pnt(812, '2026-10-10', '2026-10-12', acrec=True),
        pnt(813, '2026-10-12', '2026-10-15', meia=True),
    ]

    _, hash_confere = converter_legado(custos, frag, users, editados)

    assert hash_confere is False


def test_cache_sem_hash_conta_como_conferido(completo):
    custos, *resto = completo
    custos.pop('_input_hash')

    _, hash_confere = converter_legado(custos, *resto)

    assert hash_confere is True


def test_bloco_do_pernoite_ausente(completo):
    custos, *resto = completo
    custos.pop('pernoite_813')

    with pytest.raises(ConversaoInvalida):
        converter_legado(custos, *resto)


def test_bloco_do_pernoite_que_nao_e_dict(completo):
    custos, *resto = completo
    custos['pernoite_813'] = []

    with pytest.raises(ConversaoInvalida):
        converter_legado(custos, *resto)


def test_combinacao_ausente_no_pernoite(completo):
    custos, *resto = completo
    custos['pernoite_812'].pop('pg_cb_sit_d')

    with pytest.raises(ConversaoInvalida):
        converter_legado(custos, *resto)


def test_total_da_combinacao_ausente(completo):
    custos, *resto = completo
    custos['totais_pg_sit'].pop('pg_3s_sit_g')

    with pytest.raises(ConversaoInvalida):
        converter_legado(custos, *resto)


def test_totais_que_nao_e_dict(completo):
    custos, *resto = completo
    custos['totais_pg_sit'] = []

    with pytest.raises(ConversaoInvalida):
        converter_legado(custos, *resto)


@pytest.mark.parametrize('onde', ['pernoite', 'total'])
def test_referencia_ausente_nao_converte(completo, onde):
    custos, *resto = completo
    if onde == 'pernoite':
        custos['pernoite_812']['pg_3s_sit_c']['referencia_ausente'] = True
    else:
        custos['totais_pg_sit']['pg_3s_sit_c']['referencia_ausente'] = True

    with pytest.raises(ConversaoInvalida):
        converter_legado(custos, *resto)


@pytest.mark.parametrize(
    'valor', [None, 'oops', float('inf'), float('nan'), -1, True]
)
def test_subtotal_invalido_nao_converte(completo, valor):
    custos, *resto = completo
    custos['pernoite_812']['pg_3s_sit_c']['subtotal'] = valor

    with pytest.raises(ConversaoInvalida):
        converter_legado(custos, *resto)


def test_vals_invalido_nao_converte(completo):
    custos, *resto = completo
    custos['pernoite_812']['pg_3s_sit_c'].pop('vals')

    with pytest.raises(ConversaoInvalida):
        converter_legado(custos, *resto)


def test_total_menor_que_a_soma_dos_pernoites(completo):
    custos, *resto = completo
    custos['totais_pg_sit']['pg_3s_sit_c']['total_valor'] = 100.0

    with pytest.raises(ConversaoInvalida):
        converter_legado(custos, *resto)


def test_valor_absurdo_vira_conversao_invalida(completo):
    custos, *resto = completo
    custos['totais_pg_sit']['pg_3s_sit_c']['total_valor'] = 10**40

    with pytest.raises(ConversaoInvalida):
        converter_legado(custos, *resto)


def test_total_sem_pernoites_com_valor_nao_converte():
    custos = {'totais_pg_sit': {'pg_cp_sit_c': {'total_valor': 50.0}}}

    with pytest.raises(ConversaoInvalida):
        converter_legado(
            custos,
            CustoFragMisInput(acrec_desloc=False),
            _usuarios(('cp', 'c')),
            [],
        )
