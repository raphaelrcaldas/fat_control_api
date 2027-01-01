"""Tool `buscar_etapas`."""

from datetime import timedelta

import pytest
from fastmcp.exceptions import ToolError

from fcontrol_api.models.estatistica.etapa import Missao
from tests.api.mcp.apoio import DIA, PERIODO, _chamar, _nova_etapa

pytestmark = pytest.mark.anyio


async def test_periodo_maior_que_366_dias_recusado(cliente_mcp, valor):
    with pytest.raises(ToolError, match='366 dias'):
        await _chamar(
            cliente_mcp,
            valor,
            'buscar_etapas',
            data_ini='2024-01-01',
            data_fim='2025-01-01',
        )


async def test_periodo_de_366_dias_aceito(cliente_mcp, valor):
    resposta = await _chamar(
        cliente_mcp,
        valor,
        'buscar_etapas',
        data_ini='2024-01-01',
        data_fim='2024-12-31',
    )

    assert resposta == {'total_etapas': 0, 'truncado': False, 'missoes': []}


async def test_periodo_invertido_leva_o_detalhe_do_handler(cliente_mcp, valor):
    with pytest.raises(ToolError, match='data inicial'):
        await _chamar(
            cliente_mcp,
            valor,
            'buscar_etapas',
            data_ini='2026-02-01',
            data_fim='2026-01-01',
        )


async def test_buscar_etapas_combina_tripulante_e_esforco(
    cliente_mcp, valor, cenario
):
    resposta = await _chamar(
        cliente_mcp,
        valor,
        'buscar_etapas',
        **PERIODO,
        tripulante='ALF',
        esf_aer_id=cenario['esf'],
    )

    assert resposta['total_etapas'] == 1
    assert resposta['truncado'] is False
    [missao] = resposta['missoes']
    assert set(missao) == {'id', 'titulo', 'obs', 'etapas'}
    [etapa] = missao['etapas']
    assert etapa['id'] == cenario['etapas'][0]
    assert etapa['pax'] == 4
    assert etapa['oi_etapas'][0]['tipo_missao_cod'] == '33TT'
    assert set(etapa['tripulantes'][0]) == {
        'trip_id',
        'trig',
        'nome_guerra',
        'p_g',
        'func',
        'func_bordo',
    }


@pytest.mark.parametrize(('total', 'truncado'), [(50, False), (51, True)])
async def test_buscar_etapas_limita_a_50(
    cliente_mcp, valor, cenario, session, total, truncado
):
    # Missão mais recente: o handler a entrega antes da do cenário (3 etapas)
    recente = Missao(titulo='105', obs=None, uae='11gt')
    session.add(recente)
    await session.flush()
    session.add_all(
        _nova_etapa(recente.id, DIA + timedelta(days=1))
        for _ in range(total - 3)
    )
    await session.commit()

    resposta = await _chamar(cliente_mcp, valor, 'buscar_etapas', **PERIODO)

    assert resposta['total_etapas'] == total
    assert resposta['truncado'] is truncado
    assert [(m['id'], len(m['etapas'])) for m in resposta['missoes']] == [
        (recente.id, total - 3),
        (cenario['missao'], min(3, 53 - total)),
    ]


async def test_buscar_etapas_omite_missao_sem_etapa_no_limite(
    cliente_mcp, valor, cenario, session
):
    recente = Missao(titulo='105', obs=None, uae='11gt')
    session.add(recente)
    await session.flush()
    session.add_all(
        _nova_etapa(recente.id, DIA + timedelta(days=1)) for _ in range(50)
    )
    await session.commit()

    resposta = await _chamar(cliente_mcp, valor, 'buscar_etapas', **PERIODO)

    assert resposta['total_etapas'] == 53
    assert resposta['truncado'] is True
    assert [m['id'] for m in resposta['missoes']] == [recente.id]


async def test_buscar_etapas_omite_so_o_que_esta_em_branco(
    cliente_mcp, valor, cenario, session
):
    resposta = await _chamar(cliente_mcp, valor, 'buscar_etapas', **PERIODO)

    [missao] = resposta['missoes']
    etapa = missao['etapas'][0]
    ausentes = {'obs', 'tow', 'comb', 'lub', 'nivel', 'pqd', 'revo'}
    assert not (ausentes | {'heavy_cds'}) & set(etapa)
    assert etapa['carga'] == 0
    assert etapa['sagem'] is False
    assert etapa['parte1'] is False


async def test_buscar_etapas_omite_campos_em_branco_da_missao(
    cliente_mcp, valor, cenario, session
):
    missao = await session.get(Missao, cenario['missao'])
    missao.titulo = None
    missao.obs = None
    await session.commit()

    resposta = await _chamar(cliente_mcp, valor, 'buscar_etapas', **PERIODO)

    assert set(resposta['missoes'][0]) == {'id', 'etapas'}


@pytest.mark.parametrize(
    ('filtro', 'casa', 'esperadas', 'nao_casa'),
    [
        ('aeronave', '2853', [0, 1, 2], '2854'),
        ('regime', 'd', [0, 1, 2], 'n'),
        ('tipo_missao', '33TT', [0, 1, 2], '99ZZ'),
        ('funcao', 'mc', [2], 'lm'),
    ],
)
async def test_filtros_de_buscar_etapas(
    cliente_mcp, valor, cenario, filtro, casa, esperadas, nao_casa
):
    async def _ids(valor_filtro):
        resposta = await _chamar(
            cliente_mcp,
            valor,
            'buscar_etapas',
            **PERIODO,
            **{filtro: valor_filtro},
        )
        return [e['id'] for m in resposta['missoes'] for e in m['etapas']]

    assert await _ids(casa) == [cenario['etapas'][i] for i in esperadas]
    assert await _ids(nao_casa) == []
