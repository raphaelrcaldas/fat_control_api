"""Ausência de referência, dedupe de gratificação e leitura do cache v2.

O cálculo recusa referência ausente (nada é gravado); a leitura de cache
adulterado ou legado passa por `avaliar_cache` e devolve zeros com
`custo_inconsistente` em vez de dinheiro errado.
"""

from copy import deepcopy
from datetime import date
from decimal import Decimal

import pytest

from fcontrol_api.models.cegep.diarias import DiariaValor
from fcontrol_api.models.shared.posto_grad import Soldo
from fcontrol_api.schemas.cegep.custos import (
    CustoFragMisInput,
    CustoPernoiteInput,
    CustoUserFragInput,
)
from fcontrol_api.services.custos import calcular_custos_frag_mis
from fcontrol_api.services.custos.leitura import (
    custo_missao,
    totais_combinacao,
)
from fcontrol_api.services.custos.referencias import ReferenciasAusentes
from tests.services.custos.helpers import (
    AGORA,
    avaliar,
    calcular,
    missao,
    pnt,
)


def pernoite(pid, ini, fim, cidade=3550308):
    return CustoPernoiteInput(
        id=pid,
        data_ini=date(2026, 10, ini),
        data_fim=date(2026, 10, fim),
        meia_diaria=False,
        acrec_desloc=False,
        cidade_codigo=cidade,
    )


def _caches_zerados():
    diaria = DiariaValor(
        grupo_pg=3,
        grupo_cid=1,
        data_inicio=date(2026, 1, 1),
        valor=Decimal('0'),
        data_fim=None,
    )
    diaria.id = 1
    soldo = Soldo(
        pg='cp',
        data_inicio=date(2026, 1, 1),
        valor=Decimal('0'),
        data_fim=None,
    )
    soldo.id = 1
    return {(3, 1): [diaria]}, {'cp': [soldo]}


def _calcular(valores, soldos, sit):
    return calcular_custos_frag_mis(
        CustoFragMisInput(acrec_desloc=False),
        [CustoUserFragInput(p_g='cp', sit=sit)],
        [pernoite(1, 10, 12)],
        {'cp': 3},
        {3550308: 1},
        valores,
        soldos,
        origem='edicao',
        agora=AGORA,
    )


@pytest.mark.parametrize('sit', ['d', 'c', 'g'])
def test_referencia_zero_e_valida(sit):
    valores, soldos = _caches_zerados()
    cache = _calcular(valores, soldos, sit)
    assert cache['totais'][f'cp|{sit}']['total'] == '0.00'
    linhas = cache['pernoites']['1']['combinacoes'][f'cp|{sit}']['linhas']
    assert linhas
    assert all(linha['valor'] == '0.00' for linha in linhas)


@pytest.mark.parametrize('sit', ['d', 'c', 'g'])
def test_referencia_ausente_levanta(sit):
    with pytest.raises(ReferenciasAusentes) as exc:
        _calcular({}, {}, sit)
    tabela = 'soldo' if sit == 'g' else 'diaria'
    assert {f.tabela for f in exc.value.faltas} == {tabela}


def test_gratificacao_data_compartilhada_paga_uma_vez_mesmo_fora_de_ordem(
    caches,
):
    cache = calcular(
        [
            pnt(2, '2026-10-12', '2026-10-14'),
            pnt(1, '2026-10-10', '2026-10-12'),
        ],
        [('cp', 'g')],
    )
    total = cache['totais']['cp|g']
    assert total['dias'] == 5
    assert total['diarias'] == '0.0'
    assert Decimal(total['total']) == Decimal('199.52') * 5
    assert cache['pernoites']['1']['combinacoes']['cp|g']['dias'] == 3
    assert cache['pernoites']['2']['combinacoes']['cp|g']['dias'] == 2
    # a data compartilhada pertence ao pernoite que começa antes (id 1)
    datas_2 = [
        linha['data']
        for linha in cache['pernoites']['2']['combinacoes']['cp|g']['linhas']
    ]
    assert '2026-10-12' not in datas_2


@pytest.mark.parametrize('sit', ['c', 'd', 'g'])
def test_missao_sem_pernoites_tem_custo_zero_valido(sit):
    cache = calcular_custos_frag_mis(
        CustoFragMisInput(acrec_desloc=True),
        [CustoUserFragInput(p_g='cp', sit=sit)],
        [],
        {},
        {},
        {},
        {},
        origem='edicao',
        agora=AGORA,
    )
    assert cache['pernoites'] == {}
    assert cache['totais'][f'cp|{sit}'] == {
        'total': '0.00',
        'dias': 0,
        'diarias': '0.0',
        'acrescimo_missao': '0.00',
    }


DANOS = [
    'pernoite',
    'combinacao',
    'subtotal',
    'total_ausente',
    'total_texto',
    'total_infinito',
    'total_nulo',
]


@pytest.mark.parametrize('dano', DANOS)
def test_cache_incompleto_e_detectado_mesmo_com_hash_conferindo(caches, dano):
    pernoites = [pnt(1, '2026-10-10', '2026-10-12')]
    custos = calcular(pernoites, [('cp', 'c')])
    comb = custos['pernoites']['1']['combinacoes']
    total = custos['totais']['cp|c']
    if dano == 'pernoite':
        custos['pernoites'].pop('1')
    elif dano == 'combinacao':
        comb.pop('cp|c')
    elif dano == 'subtotal':
        comb['cp|c'].pop('subtotal')
    elif dano == 'total_ausente':
        total.pop('total')
    else:
        total['total'] = {
            'total_texto': 'oops',
            'total_infinito': float('inf'),
            'total_nulo': None,
        }[dano]
    avaliacao = avaliar(deepcopy(custos), pernoites)

    assert avaliacao.situacao == 'estrutura_invalida'
    resultado = custo_missao('cp', 'c', missao(pernoites), avaliacao)
    assert resultado['custo_inconsistente'] is True
    assert resultado['situacao_custo'] == 'estrutura_invalida'
    assert resultado['valor_total'] == 0
    totais = totais_combinacao(avaliacao, 'cp', 'c')
    assert totais['custo_inconsistente'] is True
    assert totais['valor_total'] == 0


def test_cache_legado_completo_sem_metadados_novos_continua_legivel(caches):
    """v1 sem `_input_hash` e sem os campos por combinação converte."""
    pernoites = [pnt(1, '2026-10-10', '2026-10-12')]
    custos = {
        'pernoite_1': {
            'grupo_cid': 1,
            'dias': 2,
            'ac_desloc': 0,
            'pg_cp_sit_c': {
                'grupo_pg': 3,
                'vals': [{'valor': 425.0, 'qtd': 2}],
                'subtotal': 850.0,
            },
        },
        'totais_pg_sit': {'pg_cp_sit_c': {'total_valor': 850.0}},
        'total_dias': 2,
        'total_diarias': 2,
        'acrec_desloc_missao': 0,
    }

    viva = avaliar(custos, pernoites)
    congelada = avaliar(custos, pernoites, congelada=True)

    totais = totais_combinacao(viva, 'cp', 'c')
    assert totais['valor_total'] == 850
    assert totais['dias'] == 2
    assert totais['situacao_custo'] == 'formula_anterior'
    assert totais['custo_inconsistente'] is True
    totais = totais_combinacao(congelada, 'cp', 'c')
    assert totais['valor_total'] == 850
    assert totais['custo_inconsistente'] is False


@pytest.mark.parametrize('sit', ['c', 'd', 'g'])
def test_missao_sem_pernoites_le_custo_zero_valido(caches, sit):
    custos = calcular([], [('cp', sit)], acrec_desloc=True)
    avaliacao = avaliar(custos, [], [('cp', sit)], acrec_desloc=True)

    totais = totais_combinacao(avaliacao, 'cp', sit)

    assert totais['custo_inconsistente'] is False
    assert totais['valor_total'] == totais['dias'] == totais['diarias'] == 0
    assert totais['qtd_ac_missao'] == 0


def test_gratificacao_data_compartilhada_le_cinco_dias(caches):
    pernoites = [
        pnt(2, '2026-10-12', '2026-10-14'),
        pnt(1, '2026-10-10', '2026-10-12'),
    ]
    avaliacao = avaliar(
        calcular(pernoites, [('cp', 'g')]), pernoites, [('cp', 'g')]
    )

    resultado = custo_missao('cp', 'g', missao(pernoites), avaliacao)

    assert resultado['dias'] == 5
    assert resultado['diarias'] == 0
    assert Decimal(str(resultado['valor_total'])) == Decimal('199.52') * 5
    por_id = {p['id']: p['custo']['dias'] for p in resultado['pernoites']}
    assert por_id == {1: 3, 2: 2}
