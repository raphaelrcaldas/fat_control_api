"""Testes para calcular_custos_frag_mis (cache v2)."""

from datetime import date, datetime

import pytest

from fcontrol_api.enums.posto_grad import PostoGradEnum
from fcontrol_api.schemas.cegep.custos import (
    CustoFragMisInput,
    CustoUserFragInput,
)
from fcontrol_api.services.custos import gerar_hash_custos
from fcontrol_api.services.custos.formato import CacheMissaoV2
from fcontrol_api.services.custos.referencias import ReferenciasAusentes
from tests.services.custos.helpers import (
    AGORA,
    CIDADE_GRUPO_2,
    CIDADE_SEM_GRUPO,
    SAO_PAULO,
    calcular,
    pnt,
)


def test_missao_simples_um_usuario_um_pernoite(caches):
    """
    1 usuário (Capitão comissionado) e 1 pernoite.

    Pernoite: 01 a 03/02/2026, São Paulo (grupo 1), sem meia.
    Esperado: 2 diárias de R$ 425 = R$ 850
    """
    cache = calcular(
        pernoites=[pnt(1, '2026-02-01', '2026-02-03')], users=[('cp', 'c')]
    )

    assert cache['totais']['cp|c'] == {
        'total': '850.00',
        'dias': 2,
        'diarias': '2.0',
        'acrescimo_missao': '0.00',
    }
    p = cache['pernoites']['1']
    assert p['grupo_cid'] == 1
    assert p['combinacoes']['cp|c']['subtotal'] == '850.00'
    assert p['combinacoes']['cp|c']['dias'] == 2


def test_dois_usuarios_diferentes(caches):
    """
    Capitão (grupo 3) e Cabo (grupo 4), cidade grupo 3.

    Capitão: 2 * 335 = 670
    Cabo: 2 * 280 = 560
    """
    cache = calcular(
        pernoites=[pnt(1, '2026-02-01', '2026-02-03', cidade=9999999)],
        users=[('cp', 'c'), ('cb', 'c')],
    )

    assert cache['totais']['cp|c']['total'] == '670.00'
    assert cache['totais']['cb|c']['total'] == '560.00'


def test_missao_com_gratificacao(caches):
    """Capitão (soldo R$ 9.976): 2% por dia, 3 dias = 598.56."""
    cache = calcular(
        pernoites=[pnt(1, '2026-02-01', '2026-02-03')], users=[('cp', 'g')]
    )

    assert cache['totais']['cp|g']['total'] == '598.56'
    assert cache['totais']['cp|g']['dias'] == 3
    assert cache['totais']['cp|g']['diarias'] == '0.0'
    comb = cache['pernoites']['1']['combinacoes']['cp|g']
    assert comb['dias'] == 3
    assert [linha['tipo'] for linha in comb['linhas']] == ['gratificacao'] * 3
    assert all(linha['ref']['tabela'] == 'soldo' for linha in comb['linhas'])


def test_missao_com_acrescimo_deslocamento(caches):
    """Acréscimo de deslocamento na missão e no pernoite."""
    cache = calcular(
        pernoites=[pnt(1, '2026-02-01', '2026-02-02', meia=True, acrec=True)],
        users=[('cp', 'c')],
        acrec_desloc=True,
    )

    p = cache['pernoites']['1']
    assert p['acrescimo'] == '95.00'
    # 425 + 212.5 + 95 = R$ 732,50
    assert p['combinacoes']['cp|c']['subtotal'] == '732.50'
    assert cache['totais']['cp|c']['acrescimo_missao'] == '95.00'
    assert cache['totais']['cp|c']['total'] == '827.50'


def test_gratificacao_nao_recebe_acrescimo(caches):
    cache = calcular(
        pernoites=[pnt(1, '2026-02-01', '2026-02-02', acrec=True)],
        users=[('cp', 'g'), ('cp', 'c')],
        acrec_desloc=True,
    )

    assert cache['totais']['cp|g']['acrescimo_missao'] == '0.00'
    assert cache['totais']['cp|c']['acrescimo_missao'] == '95.00'
    linhas = cache['pernoites']['1']['combinacoes']['cp|g']['linhas']
    assert all(linha['tipo'] == 'gratificacao' for linha in linhas)
    tipos_c = [
        linha['tipo']
        for linha in cache['pernoites']['1']['combinacoes']['cp|c']['linhas']
    ]
    assert tipos_c == ['diaria', 'acrescimo_pernoite']


def test_multiplos_pernoites(caches):
    """2 pernoites em cidades diferentes."""
    cache = calcular(
        pernoites=[
            pnt(1, '2026-02-01', '2026-02-03'),
            pnt(2, '2026-02-03', '2026-02-05', meia=True, cidade=9999999),
        ],
        users=[('cp', 'c')],
    )

    # Pernoite 1: 2 * 425 = 850
    assert cache['pernoites']['1']['combinacoes']['cp|c']['subtotal'] == (
        '850.00'
    )
    # Pernoite 2: 2*335 + 0.5*335 = 837.50
    assert cache['pernoites']['2']['combinacoes']['cp|c']['subtotal'] == (
        '837.50'
    )
    assert cache['totais']['cp|c']['total'] == '1687.50'


def test_enum_do_posto_vira_valor_na_chave(caches):
    cache = calcular(
        pernoites=[pnt(1, '2026-02-01', '2026-02-02')],
        users=[(PostoGradEnum.CP, 'c')],
    )
    assert list(cache['totais']) == ['cp|c']


def test_linhas_por_dia_com_ref_e_meia(caches):  # cache ids 1..n
    cache = calcular(
        pernoites=[
            pnt(
                1,
                '2026-03-10',
                '2026-03-12',
                meia=True,
                cidade=CIDADE_GRUPO_2,
            )
        ],
        users=[('3s', 'c')],
    )
    comb = cache['pernoites']['1']['combinacoes']['3s|c']
    assert [linha['tipo'] for linha in comb['linhas']] == [
        'diaria',
        'diaria',
        'meia_diaria',
    ]
    assert all(linha['ref']['tabela'] == 'diaria' for linha in comb['linhas'])
    assert comb['dias'] == 3
    assert comb['diarias'] == '2.5'


def test_grupo_padrao_marcado(caches):
    cache = calcular(
        pernoites=[
            pnt(1, '2026-03-10', '2026-03-11', cidade=CIDADE_SEM_GRUPO)
        ],
        users=[('3s', 'd')],
    )
    p = cache['pernoites']['1']
    assert p['grupo_cid'] == 3
    assert p['grupo_cid_padrao'] is True


def test_grupo_conhecido_nao_e_padrao(caches):
    cache = calcular(
        pernoites=[pnt(1, '2026-03-10', '2026-03-11')], users=[('3s', 'd')]
    )
    p = cache['pernoites']['1']
    assert p['grupo_cid'] == 1
    assert p['grupo_cid_padrao'] is False


def test_falta_de_diaria_levanta(caches):
    with pytest.raises(ReferenciasAusentes) as exc:
        calcular(
            pernoites=[pnt(1, '2019-01-01', '2019-01-03')], users=[('3s', 'd')]
        )
    assert {f.data for f in exc.value.faltas} == {
        date(2019, 1, 1),
        date(2019, 1, 2),
    }
    falta = exc.value.faltas[0]
    assert (falta.tabela, falta.p_g, falta.sit) == ('diaria', '3s', 'd')
    assert (falta.cidade_codigo, falta.grupo_pg, falta.grupo_cid) == (
        SAO_PAULO,
        3,
        1,
    )


def test_falta_de_soldo_levanta(caches):
    with pytest.raises(ReferenciasAusentes) as exc:
        calcular(
            pernoites=[pnt(1, '2019-01-01', '2019-01-01')], users=[('2t', 'g')]
        )
    [falta] = exc.value.faltas
    assert (falta.tabela, falta.p_g, falta.sit) == ('soldo', '2t', 'g')
    assert falta.data == date(2019, 1, 1)
    assert (falta.cidade_codigo, falta.grupo_pg, falta.grupo_cid) == (
        None,
        None,
        None,
    )


def test_posto_sem_grupo_levanta_por_data_remunerada(caches):
    with pytest.raises(ReferenciasAusentes) as exc:
        calcular(
            pernoites=[pnt(1, '2026-03-10', '2026-03-12', meia=True)],
            users=[('3s', 'c')],
            grupos_pg={},
        )
    assert {f.data for f in exc.value.faltas} == {
        date(2026, 3, 10),
        date(2026, 3, 11),
        date(2026, 3, 12),
    }
    assert all(f.grupo_pg is None for f in exc.value.faltas)
    assert all(f.tabela == 'diaria' for f in exc.value.faltas)


def test_faltas_de_todas_as_combinacoes_e_pernoites(caches):
    with pytest.raises(ReferenciasAusentes) as exc:
        calcular(
            pernoites=[
                pnt(1, '2019-01-01', '2019-01-02'),
                pnt(2, '2019-02-01', '2019-02-02'),
            ],
            users=[('3s', 'd'), ('2t', 'g')],
        )
    assert {(f.tabela, f.data) for f in exc.value.faltas} == {
        ('diaria', date(2019, 1, 1)),
        ('diaria', date(2019, 2, 1)),
        ('soldo', date(2019, 1, 1)),
        ('soldo', date(2019, 1, 2)),
        ('soldo', date(2019, 2, 1)),
        ('soldo', date(2019, 2, 2)),
    }


def test_sem_pernoites_sem_acrescimo(caches):
    cache = calcular(pernoites=[], users=[('3s', 'c')], acrec_desloc=True)
    assert cache['pernoites'] == {}
    assert cache['totais']['3s|c'] == {
        'total': '0.00',
        'dias': 0,
        'diarias': '0.0',
        'acrescimo_missao': '0.00',
    }


def test_um_dia_sem_meia_nao_gera_linha(caches):
    cache = calcular(
        pernoites=[pnt(1, '2026-02-01', '2026-02-01')], users=[('cp', 'c')]
    )
    comb = cache['pernoites']['1']['combinacoes']['cp|c']
    assert comb['linhas'] == []
    assert comb['subtotal'] == '0.00'
    assert comb['dias'] == 0


def test_gratificacao_dedupe_data_compartilhada(caches):
    cache = calcular(
        pernoites=[
            pnt(1, '2026-03-10', '2026-03-12'),
            pnt(2, '2026-03-12', '2026-03-14'),
        ],
        users=[('2t', 'g')],
    )
    assert cache['totais']['2t|g']['dias'] == 5
    assert cache['pernoites']['1']['combinacoes']['2t|g']['dias'] == 3
    assert cache['pernoites']['2']['combinacoes']['2t|g']['dias'] == 2


def test_gratificacao_nao_duplica_data_em_pernoite_de_um_dia(caches):
    """Data compartilhada não gera gratificação duas vezes, mesmo com meia.

    Mesmo cenário e valores do teste da fórmula anterior (correção da
    gratificação por data única).
    """
    cache = calcular(
        pernoites=[
            pnt(1, '2026-02-01', '2026-02-03'),
            pnt(2, '2026-02-03', '2026-02-03', meia=True, cidade=9999999),
        ],
        users=[('cp', 'g')],
    )

    assert cache['totais']['cp|g']['dias'] == 3
    assert cache['totais']['cp|g']['total'] == '598.56'
    primeiro = cache['pernoites']['1']['combinacoes']['cp|g']
    assert primeiro['subtotal'] == '598.56'
    assert len(primeiro['linhas']) == 3
    segundo = cache['pernoites']['2']['combinacoes']['cp|g']
    assert segundo['dias'] == 0
    assert segundo['subtotal'] == '0.00'
    assert segundo['linhas'] == []


def test_gratificacao_compartilhada_independe_da_ordem_dos_pernoites(caches):
    """Datas compartilhadas são iguais com qualquer ordem dos pernoites."""
    primeiro = pnt(1, '2026-02-01', '2026-02-03')
    segundo = pnt(2, '2026-02-03', '2026-02-05', cidade=9999999)

    for pernoites in ([primeiro, segundo], [segundo, primeiro]):
        cache = calcular(pernoites=pernoites, users=[('cp', 'g')])

        assert cache['totais']['cp|g']['dias'] == 5
        assert cache['totais']['cp|g']['total'] == '997.60'
        bloco_1 = cache['pernoites']['1']['combinacoes']['cp|g']
        assert bloco_1['dias'] == 3
        assert bloco_1['subtotal'] == '598.56'
        bloco_2 = cache['pernoites']['2']['combinacoes']['cp|g']
        assert bloco_2['dias'] == 2
        assert bloco_2['subtotal'] == '399.04'


def test_meta_e_hash(caches):
    cache = calcular(
        pernoites=[pnt(1, '2026-03-10', '2026-03-11')],
        users=[('3s', 'd')],
        origem='tarifa',
    )
    assert cache['_meta']['versao_formula'] == 2
    assert cache['_meta']['origem'] == 'tarifa'
    assert len(cache['_meta']['input_hash']) == 64


def test_resultado_valida_no_formato_v2(caches):
    cache = calcular(
        pernoites=[pnt(1, '2026-03-10', '2026-03-12', meia=True, acrec=True)],
        users=[('3s', 'd'), ('2t', 'g')],
        acrec_desloc=True,
    )
    assert CacheMissaoV2.model_validate(cache).dump() == cache


def test_resultado_deterministico(caches):
    args = {
        'pernoites': [pnt(1, '2026-03-10', '2026-03-12')],
        'users': [('3s', 'd'), ('2t', 'g'), ('1s', 'c')],
    }
    a = calcular(**args, agora=AGORA)
    b = calcular(
        **{**args, 'users': list(reversed(args['users']))}, agora=AGORA
    )
    assert a == b
    assert list(a['totais']) == ['1s|c', '2t|g', '3s|d']


def test_hash_muda_com_afast_e_regres(caches):
    base = calcular(
        pernoites=[pnt(1, '2026-03-10', '2026-03-11')], users=[('3s', 'd')]
    )

    def hash_com(**datas):
        return gerar_hash_custos(
            CustoFragMisInput(acrec_desloc=False, **datas),
            [CustoUserFragInput(p_g='3s', sit='d')],
            [pnt(1, '2026-03-10', '2026-03-11')],
        )

    assert hash_com() == base['_meta']['input_hash']
    afast = datetime(2026, 3, 10, 8, 0)
    regres = datetime(2026, 3, 11, 18, 0)
    hashes = {
        hash_com(),
        hash_com(afast=afast),
        hash_com(regres=regres),
        hash_com(afast=afast, regres=regres),
        hash_com(afast=afast.replace(hour=9), regres=regres),
    }
    assert len(hashes) == 5
