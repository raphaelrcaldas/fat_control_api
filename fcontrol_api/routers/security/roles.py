from http import HTTPStatus
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.future import select
from sqlalchemy.orm import joinedload, selectinload

from fcontrol_api.database import get_session
from fcontrol_api.models.security.resources import (
    Permissions,
    RolePermissions,
    Roles,
    UserRole,
)
from fcontrol_api.models.shared.tenant import Tenant
from fcontrol_api.models.shared.users import User
from fcontrol_api.schemas.response import ApiResponse
from fcontrol_api.schemas.security.security import (
    PermissionDetailSchema,
    RoleDetailSchema,
    RolePermissionAction,
    RoleSchema,
    UserRoleSchema,
    UserRolesUpdate,
    UserWithRole,
)
from fcontrol_api.security import (
    AdminScope,
    get_admin_scope,
    require_system_admin,
)
from fcontrol_api.services.logs import log_user_action
from fcontrol_api.utils.responses import success_response

router = APIRouter(prefix='/roles')

Session = Annotated[AsyncSession, Depends(get_session)]
Scope = Annotated[AdminScope, Depends(get_admin_scope)]

# Apenas a role 'admin' pode existir sem organização (escopo de sistema).
# As demais roles são sempre vinculadas a uma unidade.
SYSTEM_SCOPED_ROLE = 'admin'

# Auditoria do vínculo user↔role. O recurso é 'users' (não 'roles') e o
# `resource_id` é o usuário ALVO, não o id do vínculo: é assim que o evento
# aparece no histórico da página do usuário, que lê os logs por
# `resource='users'` + `resource_id=<id do usuário>`.
LOG_RESOURCE = 'users'


def _snapshot_vinculo(role_name: str, organizacao_id: str | None) -> dict:
    """Payload de auditoria de um vínculo user↔role.

    A organização entra junto porque um usuário pode ter vínculo em mais de
    uma org — sem ela, "perfil alterado" fica ambíguo na trilha. `None` é o
    escopo de sistema, e precisa de rótulo próprio: gravar vazio faria o
    histórico exibir um campo em branco.
    """
    return {
        'role': role_name,
        'organizacao': organizacao_id if organizacao_id else 'Sistema',
    }


def _ensure_org_in_scope(
    scope: AdminScope, organizacao_id: str | None
) -> None:
    """Admin de unidade só opera vínculos da própria org ativa."""
    if not scope.is_system and organizacao_id != scope.active_org:
        raise HTTPException(
            status_code=HTTPStatus.FORBIDDEN,
            detail='Operação fora do escopo da sua organização',
        )


async def _validate_role_scope(
    role_id: int, organizacao_id: str | None, session: AsyncSession
) -> Roles:
    """Valida a role e a regra de escopo (NULL só é permitido p/ admin)."""
    role = await session.get(Roles, role_id)
    if not role:
        raise HTTPException(
            status_code=HTTPStatus.NOT_FOUND,
            detail='Perfil não encontrado',
        )

    if organizacao_id is None and role.name != SYSTEM_SCOPED_ROLE:
        raise HTTPException(
            status_code=HTTPStatus.UNPROCESSABLE_ENTITY,
            detail=(
                'Apenas o perfil de administrador pode ser do sistema '
                '(sem unidade). Selecione uma unidade para este perfil.'
            ),
        )

    return role


@router.get('/', response_model=ApiResponse[list[RoleDetailSchema]])
async def list_roles(session: Session):
    stmt = (
        select(Roles)
        .options(
            selectinload(Roles.permissions)
            .selectinload(RolePermissions.permission)
            .selectinload(Permissions.resource)
        )
        .order_by(Roles.name)
    )
    result = await session.execute(stmt)
    roles = result.scalars()

    return success_response(
        data=[
            RoleDetailSchema(
                id=role.id,
                name=role.name,
                description=role.description,
                permissions=[
                    PermissionDetailSchema(
                        id=rp.permission.id,
                        resource=rp.permission.resource.name,
                        action=rp.permission.name,
                        description=rp.permission.description,
                    )
                    for rp in role.permissions
                ],
            )
            for role in roles
        ]
    )


@router.get('/users/', response_model=ApiResponse[list[UserWithRole]])
async def list_users_roles(session: Session, scope: Scope):
    # A org ativa é sempre a lente: cada contexto mostra só os vínculos
    # daquela org. "Sistema" (NULL) mostra apenas os vínculos de sistema.
    stmt = (
        select(UserRole)
        .where(UserRole.organizacao_id.is_not_distinct_from(scope.active_org))
        .options(joinedload(UserRole.user))
    )

    urs = await session.scalars(stmt)

    return success_response(data=list(urs.all()))


@router.get('/users/{user_id}', response_model=ApiResponse[list[RoleSchema]])
async def list_roles_of_user(
    user_id: int,
    session: Session,
    scope: Scope,
    organizacao_id: str | None = None,
):
    _ensure_org_in_scope(scope, organizacao_id)

    roles = await session.scalars(
        select(Roles)
        .join(UserRole, UserRole.role_id == Roles.id)
        .where(
            UserRole.user_id == user_id,
            UserRole.organizacao_id.is_not_distinct_from(organizacao_id),
        )
        .order_by(Roles.name)
    )

    return success_response(data=list(roles.all()))


@router.put('/users/{user_id}', response_model=ApiResponse[None])
async def set_user_roles(
    user_id: int, body: UserRolesUpdate, session: Session, scope: Scope
):
    _ensure_org_in_scope(scope, body.organizacao_id)

    # A trava na linha do usuário serializa gravações simultâneas: sem ela,
    # duas passariam pela comparação com `role_ids_atuais`.
    # `key_share`: não conflita com a FK do log, que travaria dois admins
    # alterando um ao outro.
    user = await session.scalar(
        select(User.id)
        .where(User.id == user_id)
        .with_for_update(key_share=True)
    )
    if user is None:
        raise HTTPException(
            status_code=HTTPStatus.NOT_FOUND,
            detail='Usuário não encontrado',
        )

    result = await session.scalars(
        select(UserRole).where(
            UserRole.user_id == user_id,
            UserRole.organizacao_id.is_not_distinct_from(body.organizacao_id),
        )
    )
    atuais = {ur.role_id: ur for ur in result.all()}

    # Sem perfil na org, o próprio admin de sistema pode se dar acesso a ela.
    # Na org ativa nunca: vazio ali é admin removido durante a requisição.
    if user_id == scope.user.id and (
        atuais or body.organizacao_id == scope.active_org
    ):
        raise HTTPException(
            status_code=HTTPStatus.FORBIDDEN,
            detail='Você não pode alterar o próprio perfil',
        )

    if body.organizacao_id is not None:
        tenant = await session.get(Tenant, body.organizacao_id)
        if not tenant:
            raise HTTPException(
                status_code=HTTPStatus.NOT_FOUND,
                detail='Organização não é um tenant da plataforma',
            )

    novos = {
        role_id: await _validate_role_scope(
            role_id, body.organizacao_id, session
        )
        for role_id in set(body.role_ids)
    }

    if atuais.keys() != set(body.role_ids_atuais):
        raise HTTPException(
            status_code=HTTPStatus.CONFLICT,
            detail='Os perfis deste usuário mudaram. Recarregue e revise.',
        )

    removidos = sorted(
        (ur for role_id, ur in atuais.items() if role_id not in novos),
        key=lambda ur: ur.role.name,
    )
    adicionados = sorted(
        (role for role_id, role in novos.items() if role_id not in atuais),
        key=lambda role: role.name,
    )

    if not removidos and not adicionados:
        return success_response(message='Perfis atualizados com sucesso')

    for ur in removidos:
        removido = _snapshot_vinculo(ur.role.name, body.organizacao_id)
        await session.delete(ur)
        await log_user_action(
            session=session,
            user_id=scope.user.id,
            action='role-delete',
            resource=LOG_RESOURCE,
            resource_id=user_id,
            before=removido,
            after={**removido, 'role': ''},
        )

    for role in adicionados:
        session.add(
            UserRole(
                user_id=user_id,
                role_id=role.id,
                organizacao_id=body.organizacao_id,
            )
        )
        await log_user_action(
            session=session,
            user_id=scope.user.id,
            action='role-add',
            resource=LOG_RESOURCE,
            resource_id=user_id,
            before=None,
            after=_snapshot_vinculo(role.name, body.organizacao_id),
        )

    await session.commit()

    return success_response(message='Perfis atualizados com sucesso')


@router.get('/{role_id}', response_model=ApiResponse[RoleDetailSchema])
async def get_role_detail(role_id: int, session: Session):
    stmt = (
        select(Roles)
        .where(Roles.id == role_id)
        .options(
            selectinload(Roles.permissions)
            .selectinload(RolePermissions.permission)
            .selectinload(Permissions.resource)
        )
    )

    role = await session.scalar(stmt)

    if not role:
        raise HTTPException(
            status_code=HTTPStatus.NOT_FOUND, detail='Perfil não encontrado'
        )

    return success_response(
        data=RoleDetailSchema(
            id=role.id,
            name=role.name,
            description=role.description,
            permissions=[
                PermissionDetailSchema(
                    id=rp.permission.id,
                    resource=rp.permission.resource.name,
                    action=rp.permission.name,
                    description=rp.permission.description,
                )
                for rp in role.permissions
            ],
        )
    )


@router.post('/users/', response_model=ApiResponse[None])
async def add_user_role(
    new_role: UserRoleSchema, session: Session, scope: Scope
):
    _ensure_org_in_scope(scope, new_role.organizacao_id)

    user = await session.scalar(
        select(User).where(User.id == new_role.user_id)
    )
    if not user:
        raise HTTPException(
            status_code=HTTPStatus.NOT_FOUND,
            detail='Usuário não encontrado',
        )

    if new_role.organizacao_id is not None:
        tenant = await session.get(Tenant, new_role.organizacao_id)
        if not tenant:
            raise HTTPException(
                status_code=HTTPStatus.NOT_FOUND,
                detail='Organização não é um tenant da plataforma',
            )

    role = await _validate_role_scope(
        new_role.role_id, new_role.organizacao_id, session
    )

    # Esta rota só dá o primeiro perfil; acumular é pelo PUT /users/{user_id}
    existente = await session.scalar(
        select(UserRole).where(
            UserRole.user_id == new_role.user_id,
            UserRole.organizacao_id.is_not_distinct_from(
                new_role.organizacao_id
            ),
        )
    )
    if existente:
        raise HTTPException(
            status_code=HTTPStatus.CONFLICT,
            detail='Usuário já possui um perfil nessa organização',
        )

    ur = UserRole(
        user_id=new_role.user_id,
        role_id=new_role.role_id,
        organizacao_id=new_role.organizacao_id,
    )

    session.add(ur)

    await log_user_action(
        session=session,
        user_id=scope.user.id,
        action='role-add',
        resource=LOG_RESOURCE,
        resource_id=new_role.user_id,
        before=None,
        after=_snapshot_vinculo(role.name, new_role.organizacao_id),
    )

    await session.commit()

    return success_response(message='Perfil cadastrado com sucesso')


@router.put('/users/', response_model=ApiResponse[None])
async def update_user_role(
    role_patch: UserRoleSchema, session: Session, scope: Scope
):
    _ensure_org_in_scope(scope, role_patch.organizacao_id)

    if role_patch.user_id == scope.user.id:
        raise HTTPException(
            status_code=HTTPStatus.FORBIDDEN,
            detail='Você não pode alterar o próprio perfil',
        )

    # Localiza o vínculo do usuário na org informada (NULL = sistema)
    result = await session.scalars(
        select(UserRole).where(
            UserRole.user_id == role_patch.user_id,
            UserRole.organizacao_id.is_not_distinct_from(
                role_patch.organizacao_id
            ),
        )
    )
    vinculos = result.all()
    if not vinculos:
        raise HTTPException(
            status_code=HTTPStatus.NOT_FOUND,
            detail='Usuário não tem perfil cadastrado nessa organização',
        )

    # Trocar "o" perfil é ambíguo para quem acumula.
    if len(vinculos) > 1:
        raise HTTPException(
            status_code=HTTPStatus.CONFLICT,
            detail='Usuário acumula perfis nessa organização',
        )

    user_reg = vinculos[0]

    role = await _validate_role_scope(
        role_patch.role_id, role_patch.organizacao_id, session
    )

    # Reenviar a mesma role é no-op: registrar isso só encheria a trilha de
    # eventos sem mudança. O nome antigo é lido antes do UPDATE (a relação
    # `role` é eager, então não dispara select aqui).
    if user_reg.role_id == role_patch.role_id:
        return success_response(message='Perfil atualizado com sucesso')

    before = _snapshot_vinculo(user_reg.role.name, role_patch.organizacao_id)

    user_reg.role_id = role_patch.role_id

    await log_user_action(
        session=session,
        user_id=scope.user.id,
        action='role-update',
        resource=LOG_RESOURCE,
        resource_id=role_patch.user_id,
        before=before,
        after=_snapshot_vinculo(role.name, role_patch.organizacao_id),
    )

    await session.commit()

    return success_response(message='Perfil atualizado com sucesso')


@router.delete('/users/', response_model=ApiResponse[None])
async def delete_user_role(
    role_body: UserRoleSchema, session: Session, scope: Scope
):
    _ensure_org_in_scope(scope, role_body.organizacao_id)

    if role_body.user_id == scope.user.id:
        raise HTTPException(
            status_code=HTTPStatus.FORBIDDEN,
            detail='Você não pode remover o próprio acesso',
        )

    result = await session.scalars(
        select(UserRole).where(
            UserRole.user_id == role_body.user_id,
            UserRole.organizacao_id.is_not_distinct_from(
                role_body.organizacao_id
            ),
        )
    )
    vinculos = {ur.role_id: ur for ur in result.all()}
    if not vinculos:
        raise HTTPException(
            status_code=HTTPStatus.NOT_FOUND,
            detail='Usuário não tem perfil cadastrado nessa organização',
        )

    user_reg = vinculos.get(role_body.role_id)
    if not user_reg:
        raise HTTPException(
            status_code=HTTPStatus.BAD_REQUEST,
            detail='Roles não conferem',
        )

    # Nome lido antes do delete, e `after` com a role vazia em vez de None:
    # o histórico monta o diff pelas chaves de `after`, então `None` exibiria
    # o evento sem dizer qual perfil saiu nem de qual organização.
    removido = _snapshot_vinculo(user_reg.role.name, role_body.organizacao_id)

    await session.delete(user_reg)

    await log_user_action(
        session=session,
        user_id=scope.user.id,
        action='role-delete',
        resource=LOG_RESOURCE,
        resource_id=role_body.user_id,
        before=removido,
        after={**removido, 'role': ''},
    )

    await session.commit()

    return success_response(message='Perfil deletado com sucesso')


@router.post(
    '/{role_id}/permissions/',
    response_model=ApiResponse[None],
    status_code=HTTPStatus.CREATED,
    dependencies=[Depends(require_system_admin)],
)
async def add_permission_to_role(
    role_id: int, body: RolePermissionAction, session: Session
):
    role = await session.get(Roles, role_id)
    if not role:
        raise HTTPException(
            status_code=HTTPStatus.NOT_FOUND,
            detail='Perfil não encontrado',
        )

    permission = await session.get(Permissions, body.permission_id)
    if not permission:
        raise HTTPException(
            status_code=HTTPStatus.NOT_FOUND,
            detail='Permissão não encontrada',
        )

    existing = await session.scalar(
        select(RolePermissions).where(
            (RolePermissions.role_id == role_id)
            & (RolePermissions.permission_id == body.permission_id)
        )
    )
    if existing:
        raise HTTPException(
            status_code=HTTPStatus.CONFLICT,
            detail='Perfil já possui esta permissão',
        )

    rp = RolePermissions(
        role_id=role_id,
        permission_id=body.permission_id,
    )
    session.add(rp)
    await session.commit()

    return success_response(
        message='Permissão adicionada ao perfil com sucesso'
    )


@router.delete(
    '/{role_id}/permissions/{permission_id}',
    response_model=ApiResponse[None],
    dependencies=[Depends(require_system_admin)],
)
async def remove_permission_from_role(
    role_id: int, permission_id: int, session: Session
):
    result = await session.scalar(
        select(RolePermissions).where(
            (RolePermissions.role_id == role_id)
            & (RolePermissions.permission_id == permission_id)
        )
    )

    if not result:
        raise HTTPException(
            status_code=HTTPStatus.NOT_FOUND,
            detail='Perfil não possui esta permissão',
        )

    await session.delete(result)
    await session.commit()

    return success_response(message='Permissão removida do perfil com sucesso')
