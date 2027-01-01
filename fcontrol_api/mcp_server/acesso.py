"""Sessão de banco e conferência de acesso de cada chamada de tool."""

from contextlib import asynccontextmanager
from dataclasses import dataclass

from fastapi import HTTPException
from fastmcp.exceptions import ToolError
from fastmcp.server.dependencies import get_access_token
from sqlalchemy.ext.asyncio import AsyncSession

from fcontrol_api.database import engine
from fcontrol_api.models.shared.users import User
from fcontrol_api.security import has_org_permission
from fcontrol_api.services.auth import user_has_org_access


@dataclass
class Ctx:
    session: AsyncSession
    user: User
    uae: str
    token_id: int


@asynccontextmanager
async def abrir_sessao():
    async with AsyncSession(engine, expire_on_commit=False) as session:
        yield session


@asynccontextmanager
async def contexto(recurso: str, acao: str, *, cadastrar: bool = False):
    """Entrega o `Ctx` da chamada ou levanta `ToolError`.

    O token só prova quem é o dono: vínculo com a unidade e permissão são
    relidos aqui, a cada chamada. `HTTPException` levantada dentro do bloco
    vira `ToolError` com o mesmo `detail`.
    """
    token = get_access_token()
    uae = token.claims['uae']

    async with abrir_sessao() as session:
        user = await session.get(User, int(token.subject))
        if user is None or not user.active:
            raise ToolError('Usuário inativo')
        if not await user_has_org_access(user.id, uae, session, 'fatcontrol'):
            raise ToolError(f'Você não tem mais acesso à organização {uae}')
        if cadastrar and not token.claims['pode_cadastrar']:
            raise ToolError('Este token permite apenas consultas')
        if not await has_org_permission(user, session, uae, recurso, acao):
            raise ToolError(f'Permissão negada: {recurso}.{acao}')

        try:
            yield Ctx(session, user, uae, token.claims['token_id'])
        except HTTPException as erro:
            raise ToolError(str(erro.detail)) from erro
