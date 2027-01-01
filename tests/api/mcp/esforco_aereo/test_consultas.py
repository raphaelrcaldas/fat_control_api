"""Tools de esforço aéreo."""

import pytest

from tests.api.mcp.apoio import _chamar

pytestmark = pytest.mark.anyio


async def test_catalogo_e_resumo(cliente_mcp, valor, cenario):
    esforcos = await _chamar(
        cliente_mcp, valor, 'buscar_esforco_aereo', busca='comae trp'
    )
    resumo = await _chamar(
        cliente_mcp, valor, 'resumo_esforco_aereo', ano=2026
    )

    assert [e['id'] for e in esforcos] == [cenario['esf']]
    assert resumo['total_voado'] == 180
