import base64
import hashlib
import logging
from datetime import datetime, timedelta
from http import HTTPStatus
from typing import Annotated
from zoneinfo import ZoneInfo

from fastapi import Depends, HTTPException, Request
from jwt import encode
from pwdlib import PasswordHash
from pwdlib.exceptions import HashVerificationError, UnknownHashError
from sqlalchemy import func
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.future import select

from fcontrol_api.database import get_session
from fcontrol_api.models.security.resources import Roles, UserRole
from fcontrol_api.models.shared.users import User
from fcontrol_api.services.auth import (
    get_user_roles,
    user_has_org_access,
    validate_user_client_access,
)
from fcontrol_api.settings import Settings

logger = logging.getLogger(__name__)
settings = Settings()
pwd_context = PasswordHash.recommended()

Session = Annotated[AsyncSession, Depends(get_session)]


def get_password_hash(password: str):
    return pwd_context.hash(password)


def verify_password(plain_password: str, hashed_password: str) -> bool:
    # Hash malformado ou de algoritmo desconhecido não pode virar 500 no
    # login: trata como credencial inválida e registra para investigação.
    try:
        return pwd_context.verify(plain_password, hashed_password)
    except (UnknownHashError, HashVerificationError):
        logger.warning('Hash de senha inválido no banco; login recusado')
        return False


def verify_pkce_challenge(code_verifier: str, code_challenge: str) -> bool:
    sha256_hash = hashlib.sha256(code_verifier.encode()).digest()
    code = base64.urlsafe_b64encode(sha256_hash).rstrip(b'=').decode()

    return code == code_challenge


def token_data(user: User, client: str, active_org: str | None = None):
    data = {
        'sub': f'{user.posto.short} {user.nome_guerra}',
        'user_id': user.id,
        'app_client': client,
        'first_login': user.first_login,
        'active_org': active_org,
    }

    return data


def create_access_token(data: dict, dev: bool = False):
    to_encode = data.copy()

    # Primeiro login: token de curta duração. A sessão só serve para a
    # troca de senha obrigatória; após a troca, o cliente reemite o token
    # (já com first_login=False) com a expiração normal.
    expire_minutes = (
        settings.FIRST_LOGIN_TOKEN_EXPIRE_MINUTES
        if data.get('first_login')
        else settings.ACCESS_TOKEN_EXPIRE_MINUTES
    )
    expire = datetime.now(tz=ZoneInfo('UTC')) + timedelta(
        minutes=expire_minutes
    )

    if dev:
        expire += timedelta(days=3650)

    to_encode.update({'exp': expire})
    encoded_jwt = encode(
        to_encode,
        base64.urlsafe_b64decode(settings.SECRET_KEY + '========'),
        algorithm=settings.ALGORITHM,
    )
    return encoded_jwt


async def get_current_user(request: Request, session: Session):
    # Verificar se middleware processou a autenticação
    if not hasattr(request.state, 'user_id'):
        raise HTTPException(
            status_code=HTTPStatus.UNAUTHORIZED, detail='Não autenticado'
        )

    user_id = request.state.user_id

    # Buscar usuário no banco
    stmt = select(User).where(User.id == user_id)
    user = await session.scalar(stmt)

    if not user:
        raise HTTPException(
            status_code=HTTPStatus.UNAUTHORIZED,
            detail='Usuário não encontrado',
        )

    if not user.active:
        raise HTTPException(
            status_code=HTTPStatus.FORBIDDEN, detail='Usuário inativo'
        )

    # Verificar permissões mínimas a cada requisição
    app_client = request.state.app_client
    if app_client:
        await validate_user_client_access(user.id, app_client, session)

    # Armazenar User em request.state
    request.state.current_user = user

    return user


async def ensure_org_not_revoked(
    user_id: int,
    active_org: str | None,
    session: AsyncSession,
    app_client: str | None,
) -> None:
    """Levanta 403 `ORG_ACCESS_REVOKED` se o usuário perdeu a org do token.

    Ponto único da regra: `require_active_org` chama sempre; os gates
    (`permission_checker`, `require_admin`, `require_system_admin`,
    `ensure_org_permission_or_owner`, resolução de tarefa em
    `/notificacoes`) chamam **ao negar**, antes da negação própria — assim
    o caminho autorizado não paga a consulta.
    Org nula (contexto Sistema) nunca gera o código.

    'ORG_ACCESS_REVOKED' é um código de contrato com os frontends: o token
    ainda aponta para uma org em que o usuário perdeu o vínculo (ou a
    lotação, no FatBird). De propósito NÃO é 'SCOPE_FORBIDDEN' (o client
    redirecionaria para /403, sem recuperação) nem 401 (derrubaria a
    sessão): o front se recupera com `POST /auth/refresh_token`, que reemite
    o token numa org válida. As rotas de recuperação (`/auth/refresh_token`,
    `/auth/switch-org`, `/users/me`) não passam por aqui.
    """
    if active_org is None:
        return

    if not await user_has_org_access(user_id, active_org, session, app_client):
        raise HTTPException(
            status_code=HTTPStatus.FORBIDDEN, detail='ORG_ACCESS_REVOKED'
        )


async def require_admin(
    request: Request,
    session: Session,
    user: Annotated[User, Depends(get_current_user)],
):
    """Valida se o usuário é admin **na organização ativa** (do token).

    Os poderes acompanham a org ativa do `OrgSwitcher`: o vínculo admin
    deve existir para `(user, active_org)`. Senão, 403 `SCOPE_FORBIDDEN` —
    ou `ORG_ACCESS_REVOKED` quando o usuário nem tem mais acesso à org.
    """
    active_org = getattr(request.state, 'active_org', None)

    # Filtra pela role: o admin pode vir acumulado com outros perfis.
    vinculo_admin = await session.scalar(
        select(UserRole.id)
        .join(Roles, Roles.id == UserRole.role_id)
        .where(
            UserRole.user_id == user.id,
            UserRole.organizacao_id.is_not_distinct_from(active_org),
            func.lower(Roles.name) == 'admin',
        )
    )

    if vinculo_admin is None:
        # Quem perdeu a org do token não é "proibido neste contexto".
        await ensure_org_not_revoked(
            user.id,
            active_org,
            session,
            getattr(request.state, 'app_client', None),
        )

        # 'SCOPE_FORBIDDEN' é um código de contrato com o frontend:
        # o interceptor (services/Api.ts) o lê em `message` e redireciona
        # para /403. Sinaliza "rota proibida neste contexto" (a org em si
        # segue válida; a revogada saiu acima) — distinto de
        # 403 de ação (ex.: _ensure_org_in_scope), que mantêm mensagem
        # humana e são tratados pelo caller (toast).
        raise HTTPException(
            status_code=HTTPStatus.FORBIDDEN, detail='SCOPE_FORBIDDEN'
        )

    return user


async def is_system_admin(
    user_id: int, session: AsyncSession, active_org: str | None
) -> bool:
    """True se o usuário age como admin de SISTEMA no contexto atual.

    Exige org ativa NULL (contexto "Sistema") **e** vínculo admin com
    `organizacao_id IS NULL`. Um admin de sistema que alternou para uma
    unidade (active_org preenchido) perde os poderes de sistema enquanto
    estiver naquele contexto.
    """
    if active_org is not None:
        return False

    vinculo_admin = await session.scalar(
        select(UserRole.id)
        .join(Roles, Roles.id == UserRole.role_id)
        .where(
            UserRole.user_id == user_id,
            UserRole.organizacao_id.is_(None),
            func.lower(Roles.name) == 'admin',
        )
    )

    return vinculo_admin is not None


async def require_system_admin(
    request: Request,
    session: Session,
    user: Annotated[User, Depends(get_current_user)],
):
    """Valida admin com escopo de SISTEMA na org ativa (ver is_system_admin).

    Levanta 403 SCOPE_FORBIDDEN fora do contexto Sistema ou sem vínculo
    admin de sistema — ou `ORG_ACCESS_REVOKED` quando o usuário nem tem
    mais acesso à org do token.
    """
    active_org = getattr(request.state, 'active_org', None)

    if not await is_system_admin(user.id, session, active_org):
        await ensure_org_not_revoked(
            user.id,
            active_org,
            session,
            getattr(request.state, 'app_client', None),
        )

        raise HTTPException(
            status_code=HTTPStatus.FORBIDDEN, detail='SCOPE_FORBIDDEN'
        )

    return user


class AdminScope:
    """Escopo de admin resolvido pela org ativa do token.

    `is_system` indica admin global (contexto "Sistema", active_org NULL);
    caso contrário, `active_org` é a unidade à qual o admin está restrito.
    """

    def __init__(self, user: User, active_org: str | None):
        self.user = user
        self.active_org = active_org

    @property
    def is_system(self) -> bool:
        return self.active_org is None


async def get_admin_scope(
    request: Request,
    user: Annotated[User, Depends(require_admin)],
) -> AdminScope:
    """Entrega o escopo do admin atual (reusa `require_admin` já validado)."""
    active_org = getattr(request.state, 'active_org', None)
    return AdminScope(user=user, active_org=active_org)


async def get_active_org(request: Request) -> str | None:
    """Org ativa do token (sigla). None = contexto 'Sistema' (sem lente)."""
    return getattr(request.state, 'active_org', None)


ActiveOrgOptional = Annotated[str | None, Depends(get_active_org)]


async def require_active_org(
    request: Request,
    session: Session,
    active_org: ActiveOrgOptional,
    user: Annotated[User, Depends(get_current_user)],
) -> str:
    """Exige uma org ativa no token, e que o usuário ainda tenha acesso a ela.

    O data-plane (tripulantes, quadrinhos, escala, indisponibilidades,
    cartões de saúde, ordens de missão) é sempre escopado por unidade.
    Sem org ativa (contexto 'Sistema', sigla NULL) não há lente de unidade,
    então estas rotas respondem 400 — nunca `ORG_ACCESS_REVOKED`.

    A org do token é revalidada a cada requisição com `user_has_org_access`
    (vínculo na org; no FatBird, lotação ativa). Sem acesso, 403
    `ORG_ACCESS_REVOKED`.
    """
    if active_org is None:
        raise HTTPException(
            status_code=HTTPStatus.BAD_REQUEST,
            detail='Selecione uma organização ativa para acessar estes dados',
        )

    await ensure_org_not_revoked(
        user.id, active_org, session, request.state.app_client
    )

    return active_org


ActiveOrg = Annotated[str, Depends(require_active_org)]


async def has_org_permission(
    user: User,
    session: AsyncSession,
    active_org: str | None,
    resource: str,
    action: str,
) -> bool:
    """Checa a permissão (resource.action) nos vínculos da org ativa.

    Mesma resolução do `permission_checker`: admin da org tem bypass;
    senão, valida o grant na união dos vínculos resolvidos por `active_org`.
    Sem vínculo nessa org, a lista de roles é vazia e a permissão é negada.
    Use dentro do handler quando o gate depende do payload — ex.: exigir
    `ordem_missao.status.update` apenas quando há troca de status.
    """
    roles = await get_user_roles(user.id, session, active_org)
    if 'admin' in roles['roles']:
        return True
    return any(
        perm['resource'] == resource and perm['name'] == action
        for perm in roles.get('perms', [])
    )


def permission_checker(resource: str, action: str):
    async def check_permission(
        request: Request,
        session: Session,
        active_org: ActiveOrgOptional,
        user: User = Depends(get_current_user),
    ) -> User:
        "Verifica se usuário tem permissão necessária."

        # Admin da organização ativa tem acesso total ao escopo dela: os
        # handlers de data-plane já filtram por `active_org`, então o
        # bypass não vaza dados de outras unidades. Resolve os vínculos pela
        # org ativa (não o de sistema), garantindo "só da org dele".
        roles = await get_user_roles(user.id, session, active_org)
        if 'admin' in roles['roles']:
            return user

        # Checa a permissão nos MESMOS vínculos resolvidos pela org ativa.
        allowed = any(
            perm['resource'] == resource and perm['name'] == action
            for perm in roles.get('perms', [])
        )
        if not allowed:
            # Rota com o gate em `dependencies=[...]` roda antes do
            # `ActiveOrg`: sem esta conferência, quem perdeu a org do token
            # receberia "Permissão negada" e o front não se recuperaria.
            await ensure_org_not_revoked(
                user.id,
                active_org,
                session,
                getattr(request.state, 'app_client', None),
            )

            raise HTTPException(
                status_code=HTTPStatus.FORBIDDEN,
                detail=f'Permissão negada: {resource}.{action}',
            )

        return user

    return check_permission


def _deny_access(resource: str, action: str) -> None:
    """Levanta o 403 de `ensure_org_permission_or_owner`."""
    raise HTTPException(
        status_code=HTTPStatus.FORBIDDEN,
        detail=f'Permissão negada: {resource}.{action}',
    )


async def ensure_org_permission_or_owner(
    user: User,
    session: AsyncSession,
    active_org: str | None,
    resource: str,
    action: str,
    owner_id: int | None,
    request: Request | None = None,
) -> None:
    """Libera a ação se o usuário é o dono OU tem a permissão na org ativa.

    Usa `has_org_permission`, então NÃO empresta grants de outra unidade.
    Uso típico: leituras self-service que o portal FatBird
    consome — o próprio militar vê o seu dado sem role; terceiros exigem a
    permissão no vínculo da org ativa (admin tem bypass). `owner_id=None`
    representa "sem dono definido" (ex.: consulta ampla, sem filtro por
    usuário), caindo direto na checagem de permissão.

    `request` é opcional e só serve a handler com `ActiveOrgOptional`, que
    não passa pelo `require_active_org`: ao negar com org ativa não nula,
    confere a org e responde `ORG_ACCESS_REVOKED` como o `ActiveOrg`.
    Handler com `ActiveOrg` já está coberto e não precisa passá-lo.
    """
    if owner_id is not None and user.id == owner_id:
        return

    if await has_org_permission(user, session, active_org, resource, action):
        return

    if request is not None:
        await ensure_org_not_revoked(
            user.id,
            active_org,
            session,
            getattr(request.state, 'app_client', None),
        )

    _deny_access(resource, action)
