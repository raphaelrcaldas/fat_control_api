"""Tool `regras_da_ficha`."""

import hashlib

import pytest

from tests.api.mcp.apoio import _chamar

pytestmark = pytest.mark.anyio


async def test_regras_com_versao_do_conteudo(cliente_mcp, valor):
    regras = await _chamar(cliente_mcp, valor, 'regras_da_ficha')

    digest = hashlib.sha256(regras['texto'].encode()).hexdigest()
    assert regras['versao'] == digest[:8]
    assert '33TT' in regras['texto']
