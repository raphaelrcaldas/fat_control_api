import secrets
from datetime import datetime, timedelta, timezone
from http import HTTPStatus
from typing import Annotated
from urllib.parse import urlparse

from fastapi import (
    APIRouter,
    Cookie,
    Depends,
    Form,
    HTTPException,
    Request,
)
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.future import select
from sqlalchemy.orm import selectinload

from fcontrol_api.database import get_session
from fcontrol_api.models.security.auth import (
    OAuth2AuthorizationCode,
    OAuth2Client,
)
from fcontrol_api.models.shared.users import User
from fcontrol_api.schemas.auth import DevTokenResponse, SwitchOrg, Token
from fcontrol_api.schemas.response import ApiResponse
from fcontrol_api.security import (
    create_access_token,
    get_current_user,
    token_data,
    verify_password,
    verify_pkce_challenge,
)
from fcontrol_api.services.auth import (
    resolve_default_org,
    user_has_org_access,
    validate_user_client_access,
)
from fcontrol_api.services.logs import log_user_action
from fcontrol_api.settings import Settings
from fcontrol_api.utils.responses import success_response

router = APIRouter(prefix='/auth', tags=['auth'])

Session = Annotated[AsyncSession, Depends(get_session)]

settings = Settings()

_DEV_LOOPBACK_HOSTS = {'localhost', '127.0.0.1'}


def _is_dev_loopback(uri: str) -> bool:
    """Aceita http://localhost:<porta> ou http://127.0.0.1:<porta>.

    Segue a RFC 8252 (OAuth 2.0 for Native Apps): em loopback, a porta
    é dinâmica e não deve ser comparada. Habilitado apenas em
    ENV=development para não vazar em produção.
    """
    try:
        parsed = urlparse(uri)
    except ValueError:
        return False
    return parsed.scheme == 'http' and parsed.hostname in _DEV_LOOPBACK_HOSTS


def _redirect_uri_allowed(client_uri: str, requested_uri: str) -> bool:
    if client_uri == requested_uri:
        return True
    if settings.ENV == 'development' and _is_dev_loopback(requested_uri):
        return True
    return False


@router.post(
    '/authorize',
    summary='Autenticar usuário e emitir código de autorização',
    response_model=ApiResponse[dict],
)
async def authorize(
    session: Session,
    client_id: str = Form(...),
    redirect_uri: str = Form(...),
    response_type: str = Form(...),
    code_challenge: str = Form(...),
    code_challenge_method: str = Form('S256'),
    saram: str = Form(...),
    password: str = Form(...),
):
    if response_type != 'code':
        raise HTTPException(
            status_code=HTTPStatus.BAD_REQUEST, detail='Invalid response_type'
        )

    if code_challenge_method != 'S256':
        raise HTTPException(
            status_code=HTTPStatus.BAD_REQUEST,
            detail='code_challenge_method must be S256',
        )

    # 1. Validar o cliente
    client = await session.scalar(
        select(OAuth2Client).where(OAuth2Client.client_id == client_id)
    )
    if not client or not _redirect_uri_allowed(
        client.redirect_uri, redirect_uri
    ):
        raise HTTPException(
            status_code=HTTPStatus.BAD_REQUEST,
            detail='Invalid client or redirect_uri',
        )

    # 2. Autenticar o usuário
    user = await session.scalar(select(User).where(User.saram == saram))
    if not user or not verify_password(password, user.password):
        raise HTTPException(
            status_code=HTTPStatus.UNAUTHORIZED, detail='Credenciais inválidas'
        )

    # 2.1. Verficar se usuário esta ativo
    if not user.active:
        raise HTTPException(
            status_code=HTTPStatus.UNAUTHORIZED,
            detail='Conta inativa. Contate o suporte',
        )

    # 2.5 Verificar permissões mínimas baseado no cliente
    await validate_user_client_access(user.id, client.client_id, session)

    # 3. Gerar e salvar o código de autorização de uso único
    auth_code = secrets.token_urlsafe(32)
    expires_at = datetime.now(timezone.utc) + timedelta(minutes=5)

    new_auth_code = OAuth2AuthorizationCode(
        code=auth_code,
        user_id=user.id,
        client_id=client.id,
        code_challenge=code_challenge,
        code_challenge_method=code_challenge_method,
        expires_at=expires_at,
    )

    session.add(new_auth_code)
    await session.commit()

    return success_response(data={'code': auth_code})


@router.post(
    '/token',
    summary='Trocar código de autorização por token',
    response_model=ApiResponse[Token],
)
async def exchange_code_for_token(
    request: Request,
    session: Session,
    pkce_code_verifier: Annotated[str | None, Cookie()] = None,
    grant_type: str = Form(...),
    code: str = Form(...),
    redirect_uri: str = Form(...),
    client_id: str = Form(...),
):
    """
    Este endpoint troca um código de autorização válido por um access token.
    Ele espera que o code_verifier seja enviado em um cookie HttpOnly.
    """
    if grant_type != 'authorization_code':
        raise HTTPException(
            status_code=HTTPStatus.BAD_REQUEST, detail='Unsupported grant_type'
        )

    if not pkce_code_verifier:
        raise HTTPException(
            status_code=HTTPStatus.BAD_REQUEST,
            detail='PKCE code verifier cookie not found.',
        )

    # 1. Buscar o código de autorização no banco
    auth_code_obj = await session.scalar(
        select(OAuth2AuthorizationCode)
        .options(selectinload(OAuth2AuthorizationCode.client))
        .where(OAuth2AuthorizationCode.code == code)
    )

    if not auth_code_obj:
        raise HTTPException(
            status_code=HTTPStatus.BAD_REQUEST,
            detail='Invalid authorization code',
        )

    # Extrair dados e consumir o código imediatamente (single-use).
    # Commit antes das validações: impede reutilização do code mesmo que
    # as validações seguintes falhem.

    stored_client_id = auth_code_obj.client.client_id
    stored_redirect_uri = auth_code_obj.client.redirect_uri
    stored_expires_at = auth_code_obj.expires_at
    stored_code_challenge = auth_code_obj.code_challenge
    stored_user_id = auth_code_obj.user_id

    await session.delete(auth_code_obj)
    await session.commit()

    # 2. Validar o código (cliente, redirect_uri, expiração)
    if stored_client_id != client_id:
        raise HTTPException(
            status_code=HTTPStatus.BAD_REQUEST, detail='Client ID mismatch'
        )
    if not _redirect_uri_allowed(stored_redirect_uri, redirect_uri):
        raise HTTPException(
            status_code=HTTPStatus.BAD_REQUEST, detail='Redirect URI mismatch'
        )
    if datetime.now(timezone.utc) > stored_expires_at:
        raise HTTPException(
            status_code=HTTPStatus.BAD_REQUEST,
            detail='Authorization code expired',
        )

    # 3. Verificação PKCE (usando o verifier do cookie)
    if not verify_pkce_challenge(pkce_code_verifier, stored_code_challenge):
        raise HTTPException(
            status_code=HTTPStatus.BAD_REQUEST, detail='Invalid code_verifier'
        )

    # 4. Código consumido e validado — buscar o usuário
    user = await session.get(User, stored_user_id)

    if not user:
        raise HTTPException(
            status_code=HTTPStatus.INTERNAL_SERVER_ERROR,
            detail='Usuário associado ao código não encontrado',
        )

    # --- Geração de Token ---
    user_agent = request.headers.get('user-agent')

    await log_user_action(
        session=session,
        user_id=user.id,
        action='login',
        resource='auth',
        resource_id=None,
        before=None,
        after={'user_agent': user_agent, 'client': client_id},
    )

    await session.commit()

    active_org = await resolve_default_org(user.id, session, client_id)
    data = token_data(user, client_id, active_org)
    access_token = create_access_token(data=data)

    return success_response(
        data=Token(
            first_login=user.first_login,
            access_token=access_token,
            token_type='bearer',
        )
    )


@router.post(
    '/refresh_token',
    summary='Renovar token, revalidando a organização ativa',
    response_model=ApiResponse[Token],
)
async def refresh_access_token(
    request: Request,
    session: Session,
    user: User = Depends(get_current_user),
):
    """Reemite o token revalidando a org ativa.

    Se o vínculo da org do token deixou de existir, reemite na org que
    resta ao usuário (a mesma regra do login) em vez de perpetuá-la.
    """
    active_org = request.state.active_org
    if not await user_has_org_access(
        user.id, active_org, session, request.state.app_client
    ):
        active_org = await resolve_default_org(
            user.id, session, request.state.app_client
        )

    data = token_data(user, request.state.app_client, active_org)
    new_access_token = create_access_token(data=data)
    return success_response(
        data=Token(
            first_login=user.first_login,
            access_token=new_access_token,
            token_type='bearer',
        )
    )


@router.post(
    '/switch-org',
    summary='Trocar a organização ativa e obter novo token',
    response_model=ApiResponse[Token],
)
async def switch_org(
    body: SwitchOrg,
    request: Request,
    session: Session,
    user: Annotated[User, Depends(get_current_user)],
):
    """Alterna a org ativa do usuário, reemitindo o token.

    Valida que o usuário pode assumir a org no contexto do cliente:
    no FATBIRD, ter lotação ativa de tripulante naquela sigla; nos
    demais, um vínculo (UserRole) na org (NULL = escopo de sistema).
    """
    allowed = await user_has_org_access(
        user.id, body.organizacao_id, session, request.state.app_client
    )
    if not allowed:
        raise HTTPException(
            status_code=HTTPStatus.FORBIDDEN,
            detail='Usuário não possui vínculo nessa organização',
        )

    data = token_data(user, request.state.app_client, body.organizacao_id)
    access_token = create_access_token(data=data)
    return success_response(
        data=Token(
            first_login=user.first_login,
            access_token=access_token,
            token_type='bearer',
        )
    )


@router.post(
    '/dev_login',
    summary='Gerar token de outro usuário (só em desenvolvimento)',
    response_model=ApiResponse[DevTokenResponse],
)
async def dev_login(
    user_id: int,
    session: Session,
    request: Request,
    user: User = Depends(get_current_user),
):
    """
    Endpoint exclusivo para desenvolvimento.
    Permite gerar token de qualquer usuário para testar diferentes perfis.

    Restrições:
    - Somente funciona em ambiente de desenvolvimento (ENV=development)
    - Somente o usuário com id=1 pode usar
    - Token expira em 7 dias
    """
    settings = Settings()

    # Bloquear em produção
    if settings.ENV != 'development':
        raise HTTPException(
            status_code=HTTPStatus.FORBIDDEN,
            detail='Endpoint só disponível em ambiente de desenvolvimento',
        )

    # Verificar se é o usuário admin (id=1)
    if not user or user.id != 1:
        raise HTTPException(
            status_code=HTTPStatus.FORBIDDEN,
            detail='Apenas o administrador pode usar este endpoint',
        )

    # Buscar usuário alvo
    db_user = await session.get(User, user_id)
    if not db_user:
        raise HTTPException(
            status_code=HTTPStatus.NOT_FOUND,
            detail=f'Usuário com id={user_id} não encontrado',
        )

    # Logging de auditoria
    await log_user_action(
        session=session,
        user_id=user.id,
        action='dev_login',
        resource='auth',
        resource_id=user_id,
        before=None,
        after={
            'target_user': f'{db_user.posto.short} {db_user.nome_guerra}'
            if db_user.posto
            else db_user.nome_guerra,
            'ip': request.client.host,
            'user_agent': request.headers.get('user-agent'),
        },
    )
    await session.commit()

    # Gerar token com expiração de 7 dias
    active_org = await resolve_default_org(
        db_user.id, session, request.state.app_client
    )
    data = token_data(db_user, request.state.app_client, active_org)
    access_token = create_access_token(data=data, dev=True)

    target_user = (
        f'{db_user.posto.short} {db_user.nome_guerra}'
        if db_user.posto
        else db_user.nome_guerra
    )

    return success_response(
        data=DevTokenResponse(
            access_token=access_token,
            token_type='bearer',
            target_user=target_user,
            expires_in_days=7,
        ),
        message=f'Token de desenvolvimento gerado para {target_user}',
    )
