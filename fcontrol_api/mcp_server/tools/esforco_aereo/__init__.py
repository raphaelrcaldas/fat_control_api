"""Área de esforço aéreo."""

from fcontrol_api.mcp_server.tools.esforco_aereo.consultas import (
    buscar_esforco_aereo,
    resumo_esforco_aereo,
)

TOOLS = {
    buscar_esforco_aereo: {'readOnlyHint': True},
    resumo_esforco_aereo: {'readOnlyHint': True},
}
