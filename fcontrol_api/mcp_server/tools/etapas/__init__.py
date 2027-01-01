"""Área de etapas de voo e da leitura da ficha."""

from fcontrol_api.mcp_server.tools.etapas.cadastro import (
    cadastrar_etapas,
    validar_etapas,
)
from fcontrol_api.mcp_server.tools.etapas.consultas import (
    buscar_etapas,
    listar_tipos_missao,
)
from fcontrol_api.mcp_server.tools.etapas.ficha import regras_da_ficha

TOOLS = {
    regras_da_ficha: {'readOnlyHint': True},
    buscar_etapas: {'readOnlyHint': True},
    listar_tipos_missao: {'readOnlyHint': True},
    validar_etapas: {'readOnlyHint': False, 'destructiveHint': False},
    cadastrar_etapas: {
        'readOnlyHint': False,
        'destructiveHint': False,
        'idempotentHint': True,
    },
}
