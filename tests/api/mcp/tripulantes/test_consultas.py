"""Tools de tripulantes."""

import json

import pytest
from fastmcp.exceptions import ToolError

from fcontrol_api.models.shared.tripulantes import Tripulante
from fcontrol_api.models.shared.users import User
from tests.api.mcp.apoio import CHAVES_TRIPULANTE, NOME_COMPLETO, _chamar

pytestmark = pytest.mark.anyio


async def test_buscar_tripulante_so_cinco_chaves_da_propria_unidade(
    cliente_mcp, valor, cenario
):
    achados = await _chamar(
        cliente_mcp, valor, 'buscar_tripulante', busca='alfa'
    )

    assert [t['id'] for t in achados] == [cenario['alfa']]
    assert set(achados[0]) == CHAVES_TRIPULANTE


async def test_buscar_tripulante_filtra_funcao(cliente_mcp, valor, cenario):
    achados = await _chamar(
        cliente_mcp, valor, 'buscar_tripulante', busca='a', funcao='mc'
    )

    assert [t['trig'] for t in achados] == ['BRV']


@pytest.mark.parametrize('inativo', ['tripulante', 'usuario'])
async def test_buscar_tripulante_inativo_so_quando_pedido(
    cliente_mcp, valor, cenario, session, inativo
):
    trip = await session.get(Tripulante, cenario['alfa'])
    if inativo == 'tripulante':
        trip.active = False
    else:
        (await session.get(User, trip.user_id)).active = False
    await session.commit()

    padrao = await _chamar(
        cliente_mcp, valor, 'buscar_tripulante', busca='alfa'
    )
    todos = await _chamar(
        cliente_mcp,
        valor,
        'buscar_tripulante',
        busca='alfa',
        incluir_inativos=True,
    )

    assert padrao == []
    assert [t['id'] for t in todos] == [cenario['alfa']]
    assert set(todos[0]) == CHAVES_TRIPULANTE | {'ativo'}
    assert todos[0]['ativo'] is False


@pytest.mark.parametrize('mes', [9, None])
async def test_horas_sem_dado_cadastral(cliente_mcp, valor, cenario, mes):
    async with cliente_mcp(valor) as cliente:
        resultado = await cliente.call_tool(
            'horas_tripulante',
            {'trip_id': cenario['alfa'], 'ano': 2026, 'mes': mes},
        )

    assert set(resultado.data['tripulante']) == {
        'id',
        'trig',
        'nome_guerra',
        'p_g',
    }
    bruto = json.dumps(resultado.data) + ''.join(
        bloco.text for bloco in resultado.content
    )
    assert NOME_COMPLETO not in bruto
    assert 'nome_completo' not in bruto
    assert 'user_id' not in bruto


async def test_horas_de_tripulante_de_outra_unidade(
    cliente_mcp, valor, cenario
):
    with pytest.raises(ToolError, match='Tripulante não encontrado'):
        await _chamar(
            cliente_mcp,
            valor,
            'horas_tripulante',
            trip_id=cenario['fora'],
            ano=2026,
        )


async def test_buscar_tripulante_com_inativos_marca_o_ativo(
    cliente_mcp, valor, cenario
):
    [achado] = await _chamar(
        cliente_mcp,
        valor,
        'buscar_tripulante',
        busca='alfa',
        incluir_inativos=True,
    )

    assert achado['ativo'] is True
