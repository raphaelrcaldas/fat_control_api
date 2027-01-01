from datetime import datetime, timezone
from http import HTTPStatus
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Path
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from fcontrol_api.database import get_session
from fcontrol_api.models.security.mcp import McpToken
from fcontrol_api.models.shared.users import User
from fcontrol_api.schemas.mcp import (
    McpTokenCreate,
    McpTokenCreated,
    McpTokenOut,
)
from fcontrol_api.schemas.response import ApiErrorResponse, ApiResponse
from fcontrol_api.security import (
    ActiveOrg,
    get_current_user,
    permission_checker,
    verify_password,
)
from fcontrol_api.services.logs import log_user_action
from fcontrol_api.services.mcp_tokens import gerar_token
from fcontrol_api.utils.responses import success_response

Session = Annotated[AsyncSession, Depends(get_session)]
CurrentUser = Annotated[User, Depends(get_current_user)]

router = APIRouter(prefix='/mcp-tokens', tags=['Tokens MCP'])


@router.post(
    '/',
    summary='Gerar token pessoal do MCP',
    status_code=HTTPStatus.CREATED,
    response_model=ApiResponse[McpTokenCreated],
    responses={
        HTTPStatus.BAD_REQUEST: {
            'model': ApiErrorResponse,
            'description': 'Senha incorreta ou sem organização ativa',
        },
    },
)
async def create_mcp_token(
    payload: McpTokenCreate,
    session: Session,
    active_org: ActiveOrg,
    user: Annotated[User, Depends(permission_checker('mcp.tokens', 'create'))],
):
    """Gera um token para o servidor MCP agir em nome do próprio usuário.

    Exige `mcp.tokens.create` e a senha atual. O token fica preso à
    organização ativa e não autentica as demais rotas da API. O valor vem
    somente nesta resposta. É revogado quando a senha do usuário é alterada
    ou redefinida. Com a troca de senha pendente responde 403
    `PASSWORD_CHANGE_REQUIRED`.
    """
    # O JWT de uma sessão antiga não sabe da redefinição; o banco sabe.
    if user.first_login:
        raise HTTPException(
            status_code=HTTPStatus.FORBIDDEN,
            detail='PASSWORD_CHANGE_REQUIRED',
        )

    # 400, e não 401: os fronts encerram a sessão em qualquer 401.
    if not verify_password(payload.senha, user.password):
        raise HTTPException(
            status_code=HTTPStatus.BAD_REQUEST, detail='Senha incorreta'
        )

    registro, valor = await gerar_token(
        session,
        user_id=user.id,
        uae=active_org,
        nome=payload.nome,
        dias=payload.dias,
        pode_cadastrar=payload.pode_cadastrar,
    )

    await log_user_action(
        session=session,
        user_id=user.id,
        action='create',
        resource='mcp.tokens',
        resource_id=registro.id,
        after={
            'nome': registro.nome,
            'uae': registro.uae,
            'pode_cadastrar': registro.pode_cadastrar,
            'expires_at': registro.expires_at.isoformat(),
        },
    )

    await session.commit()

    data = McpTokenCreated(
        **McpTokenOut.model_validate(registro).model_dump(), token=valor
    )

    return success_response(data=data)


@router.get(
    '/',
    summary='Listar os próprios tokens do MCP',
    response_model=ApiResponse[list[McpTokenOut]],
)
async def list_mcp_tokens(session: Session, user: CurrentUser):
    """Lista os tokens do próprio usuário, de todas as organizações,
    inclusive vencidos e revogados. O valor do token não é devolvido."""
    tokens = await session.scalars(
        select(McpToken)
        .where(McpToken.user_id == user.id)
        .order_by(McpToken.created_at.desc(), McpToken.id.desc())
    )

    return success_response(data=tokens.all())


@router.delete(
    '/{token_id}',
    summary='Revogar um token do MCP',
    response_model=ApiResponse[None],
    responses={
        HTTPStatus.NOT_FOUND: {
            'model': ApiErrorResponse,
            'description': 'Token inexistente ou de outro usuário',
        },
    },
)
async def revoke_mcp_token(
    token_id: Annotated[int, Path(ge=1, le=2_147_483_647)],
    session: Session,
    user: CurrentUser,
):
    """Revoga em definitivo um token do próprio usuário, de qualquer
    organização. Revogar de novo responde sucesso e mantém a data original."""
    registro = await session.scalar(
        select(McpToken).where(
            McpToken.id == token_id, McpToken.user_id == user.id
        )
    )
    if registro is None:
        raise HTTPException(
            status_code=HTTPStatus.NOT_FOUND, detail='Token não encontrado'
        )

    if registro.revoked_at is None:
        registro.revoked_at = datetime.now(timezone.utc)
        await log_user_action(
            session=session,
            user_id=user.id,
            action='revoke',
            resource='mcp.tokens',
            resource_id=registro.id,
        )
        await session.commit()

    return success_response(message='Token revogado')
