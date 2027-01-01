"""Área de tripulantes."""

from fcontrol_api.mcp_server.tools.tripulantes.consultas import (
    buscar_tripulante,
    horas_tripulante,
)

TOOLS = {
    buscar_tripulante: {'readOnlyHint': True},
    horas_tripulante: {'readOnlyHint': True},
}
