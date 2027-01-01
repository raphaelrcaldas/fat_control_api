"""Middleware ASGI que sobe o servidor MCP na primeira chamada a `/mcp`."""

import asyncio
import importlib
import logging

from starlette.responses import JSONResponse, Response
from starlette.types import ASGIApp, Receive, Scope, Send

from fcontrol_api.schemas.response import ApiErrorResponse
from fcontrol_api.services.mcp_tokens import PREFIXO

logger = logging.getLogger(__name__)

# Este servidor não usa OAuth. O cliente MCP sonda estes caminhos antes de
# usar o token; o 401 do JWT o faria crer que há um fluxo OAuth a seguir.
DESCOBERTA_OAUTH = (
    '/.well-known/oauth-protected-resource',
    '/.well-known/oauth-authorization-server',
    '/.well-known/openid-configuration',
)


def _e_descoberta_oauth(path: str) -> bool:
    return any(
        path == base or path.startswith(f'{base}/')
        for base in DESCOBERTA_OAUTH
    )


def _tem_token_pessoal(scope: Scope) -> bool:
    """`Authorization: Bearer fcmcp_...`; o esquema ignora maiúsculas."""
    cabecalho = dict(scope['headers']).get(b'authorization', b'')
    esquema, _, valor = cabecalho.decode('latin-1').partition(' ')

    return esquema.lower() == 'bearer' and valor.startswith(PREFIXO)


class McpSobDemanda:
    """Atende `/mcp` com o app do FastMCP e responde 404 à descoberta OAuth.

    O resto é repassado intocado.

    Deve ser o middleware mais externo: `/mcp` tem autenticação própria e
    não passa pelo CORS nem pelo JWT do login. Sem token pessoal, responde
    401 sem carregar o FastMCP; quem valida o token é o servidor MCP.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app
        # Task que mantém o lifespan do app MCP aberto
        self.tarefa: asyncio.Task | None = None
        self._pronto: asyncio.Future[ASGIApp] | None = None
        self._lock = asyncio.Lock()

    async def __call__(
        self, scope: Scope, receive: Receive, send: Send
    ) -> None:
        if scope['type'] == 'http' and _e_descoberta_oauth(scope['path']):
            await Response(status_code=404)(scope, receive, send)
            return

        if scope['type'] != 'http' or scope['path'].rstrip('/') != '/mcp':
            await self.app(scope, receive, send)
            return

        if not _tem_token_pessoal(scope):
            resposta = JSONResponse(
                ApiErrorResponse(
                    message='Token pessoal do MCP não fornecido',
                    path=scope['path'],
                ).model_dump(mode='json'),
                status_code=401,
                headers={'WWW-Authenticate': 'Bearer'},
            )
            await resposta(scope, receive, send)
            return

        mcp_app = await self._iniciar()
        await mcp_app(
            {**scope, 'path': '/mcp', 'raw_path': b'/mcp'}, receive, send
        )

    async def _iniciar(self) -> ASGIApp:
        async with self._lock:
            # Task encerrada é falha: tenta de novo, sem guardar o erro
            if self.tarefa is None or self.tarefa.done():
                self._pronto = asyncio.get_running_loop().create_future()
                self.tarefa = asyncio.create_task(self._manter(self._pronto))
            # shield: o cliente que desiste não cancela a partida
            return await asyncio.shield(self._pronto)

    @staticmethod
    async def _manter(pronto: asyncio.Future) -> None:
        """Mantém o lifespan aberto, na mesma task que o abriu."""
        try:
            # Import dinâmico: o FastMCP não pesa no cold start da API. Em
            # outra thread, para a partida não travar as demais rotas
            servidor = await asyncio.to_thread(
                importlib.import_module, 'fcontrol_api.mcp_server.servidor'
            )
            mcp_app = servidor.criar_mcp().http_app(
                path='/mcp',
                stateless_http=True,
                json_response=True,
                # A máquina suspende e não há cookie a proteger
                host_origin_protection=False,
            )
            async with mcp_app.router.lifespan_context(mcp_app):
                pronto.set_result(mcp_app)
                await asyncio.Event().wait()
        except Exception as erro:
            logger.exception('Servidor MCP interrompido')
            if not pronto.done():
                pronto.set_exception(erro)
