"""Montagem do servidor MCP: autenticação, instruções e tools."""

from pathlib import Path

from fastmcp import FastMCP
from fastmcp.server.auth import AccessToken, TokenVerifier

from fcontrol_api.mcp_server import acesso
from fcontrol_api.mcp_server.erros import ErrosDeArgumento
from fcontrol_api.mcp_server.tools import TOOLS
from fcontrol_api.services.mcp_tokens import verificar_token

# Contexto geral, o mesmo para todas as áreas; vai em toda conversa
CONTEXTO = Path(__file__).with_name('contexto.md')


class VerificadorToken(TokenVerifier):
    """Aceita só os tokens pessoais gerados na API (não o JWT do login)."""

    async def verify_token(self, token: str) -> AccessToken | None:
        async with acesso.abrir_sessao() as session:
            registro = await verificar_token(session, token)

        if registro is None:
            return None

        return AccessToken(
            token=token,
            client_id=str(registro.id),
            scopes=[],
            subject=str(registro.user_id),
            claims={
                'uae': registro.uae,
                'token_id': registro.id,
                'pode_cadastrar': registro.pode_cadastrar,
            },
        )


def criar_mcp() -> FastMCP:
    mcp = FastMCP(
        'fatcontrol',
        instructions=CONTEXTO.read_text(encoding='utf-8'),
        auth=VerificadorToken(),
        mask_error_details=True,
    )
    mcp.add_middleware(ErrosDeArgumento())
    for tool, anotacoes in TOOLS.items():
        mcp.tool(tool, annotations=anotacoes)

    return mcp
