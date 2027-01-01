"""Tools do MCP, uma pasta por área, com as suas tools e as suas regras.

Cada área declara `TOOLS`: tool -> anotações (leitura ou escrita). Como
crescer: `docs/ai/rules/mcp.md`.

A tool chama o handler da rota correspondente. A chamada direta não executa
as dependencies da rota nem os limites de `Query`/`Path`: a permissão vem de
`contexto` e os limites, da assinatura.
"""

from fcontrol_api.mcp_server.tools import esforco_aereo, etapas, tripulantes

TOOLS = {**etapas.TOOLS, **tripulantes.TOOLS, **esforco_aereo.TOOLS}
