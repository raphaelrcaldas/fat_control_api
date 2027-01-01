"""Token pessoal do MCP: geração, verificação e revogação."""

import hashlib
import secrets
from datetime import datetime, timedelta, timezone

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from fcontrol_api.models.security.mcp import McpToken
from fcontrol_api.models.shared.users import User

PREFIXO = 'fcmcp_'


def _hash(valor: str) -> str:
    return hashlib.sha256(valor.encode()).hexdigest()


async def gerar_token(
    session: AsyncSession,
    *,
    user_id: int,
    uae: str,
    nome: str,
    dias: int,
    pode_cadastrar: bool,
) -> tuple[McpToken, str]:
    """Adiciona um token à sessão (sem commit) e devolve o valor em claro."""
    valor = PREFIXO + secrets.token_urlsafe(32)
    registro = McpToken(
        user_id=user_id,
        uae=uae,
        nome=nome,
        token_hash=_hash(valor),
        pode_cadastrar=pode_cadastrar,
        expires_at=datetime.now(timezone.utc) + timedelta(days=dias),
    )
    session.add(registro)
    await session.flush()

    return registro, valor


async def verificar_token(
    session: AsyncSession, valor: str
) -> McpToken | None:
    """Devolve o token utilizável e grava o uso (faz commit).

    `None` para token inexistente, vencido ou revogado, e para dono inativo
    ou com troca de senha pendente.
    """
    agora = datetime.now(timezone.utc)
    registro = await session.scalar(
        select(McpToken)
        .join(User, User.id == McpToken.user_id)
        .where(
            McpToken.token_hash == _hash(valor),
            McpToken.expires_at > agora,
            McpToken.revoked_at.is_(None),
            User.active.is_(True),
            User.first_login.is_(False),
        )
    )
    if registro is None:
        return None

    registro.last_used_at = agora
    await session.commit()

    return registro


async def revogar_tokens_do_usuario(
    session: AsyncSession, user_id: int
) -> None:
    """Revoga os tokens ainda não revogados do usuário (sem commit)."""
    await session.execute(
        update(McpToken)
        .where(McpToken.user_id == user_id, McpToken.revoked_at.is_(None))
        .values(revoked_at=datetime.now(timezone.utc))
    )
