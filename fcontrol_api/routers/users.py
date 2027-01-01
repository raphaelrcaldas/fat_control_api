from datetime import date, datetime
from http import HTTPStatus
from typing import Annotated
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy import func, or_, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.future import select

from fcontrol_api.database import get_session
from fcontrol_api.enums.especialidade import EspecialidadeEnum
from fcontrol_api.enums.quadro import QuadroEnum
from fcontrol_api.models.security.logs import UserActionLog
from fcontrol_api.models.shared.tripulantes import Tripulante
from fcontrol_api.models.shared.users import User, UserPromo
from fcontrol_api.schemas.logs import UserActionLogOut
from fcontrol_api.schemas.response import (
    ApiErrorResponse,
    ApiPaginatedResponse,
    ApiResponse,
)
from fcontrol_api.schemas.users import (
    PwdSchema,
    UserExport,
    UserExportRequest,
    UserFull,
    UserProfile,
    UserPromoCreate,
    UserPromoPublic,
    UserPublic,
    UserSchema,
    UserUpdate,
)
from fcontrol_api.security import (
    ActiveOrg,
    ActiveOrgOptional,
    ensure_org_permission_or_owner,
    get_current_user,
    get_password_hash,
    permission_checker,
    require_admin,
)
from fcontrol_api.services.auth import get_user_roles, list_user_orgs
from fcontrol_api.services.logs import log_user_action
from fcontrol_api.services.mcp_tokens import revogar_tokens_do_usuario
from fcontrol_api.services.users import (
    check_user_conflicts,
    sincronizar_ult_promo,
    validate_promo_hierarchy,
)
from fcontrol_api.settings import Settings
from fcontrol_api.utils.responses import paginated_response, success_response

Session = Annotated[AsyncSession, Depends(get_session)]
CurrentUser = Annotated[User, Depends(get_current_user)]

router = APIRouter(prefix='/users', tags=['users'])

# O container roda em UTC: `date.today()` viraria o dia seguinte às 21h.
FUSO_LOCAL = ZoneInfo('America/Sao_Paulo')


def _ensure_promo_nao_futura(data: date) -> None:
    if data > datetime.now(FUSO_LOCAL).date():
        raise HTTPException(
            status_code=HTTPStatus.BAD_REQUEST,
            detail='A data da promoção não pode ser futura',
        )


def _ensure_user_in_active_org(
    db_user: User, active_org: str | None, requester: User
) -> None:
    """Bloqueia acesso a usuário de outra unidade (escopo por org ativa).

    Fora do contexto Sistema (`active_org` NULL), o alvo precisa pertencer à
    org ativa. O próprio usuário (self-service) é sempre exceção. Cross-org
    responde 404 para não revelar a existência do registro em outra unidade.
    """
    if requester.id == db_user.id:
        return
    if active_org is not None and db_user.unidade != active_org:
        raise HTTPException(
            status_code=HTTPStatus.NOT_FOUND, detail='Usuário não encontrado'
        )


@router.get(
    '/me',
    summary='Obter o próprio usuário',
    response_model=ApiResponse[UserProfile],
)
async def read_users_me(
    request: Request,
    session: Session,
    current_user: CurrentUser,
):
    active_org = getattr(request.state, 'active_org', None)
    app_client = getattr(request.state, 'app_client', None)
    permissions = await get_user_roles(current_user.id, session, active_org)

    roles = permissions['roles']

    # Escopos de org disponíveis: vínculos (fatcontrol) ou lotações de
    # tripulante (fatbird). A fonte depende do cliente OAuth do token.
    orgs = await list_user_orgs(current_user.id, session, app_client)

    profile = UserProfile(
        id=current_user.id,
        posto=current_user.p_g,
        nome_guerra=current_user.nome_guerra,
        # `role` atende o client anterior ao acúmulo de perfis.
        role='admin' if 'admin' in roles else next(iter(roles), None),
        roles=roles,
        permissions=permissions['perms'],
        active_org=active_org,
        orgs=orgs,
    )

    return success_response(data=profile)


@router.post(
    '/change-pwd',
    summary='Alterar a própria senha',
    response_model=ApiResponse[None],
)
async def change_pwd(
    pwd_schema: PwdSchema,
    session: Session,
    current_user: CurrentUser,
):
    """Define a senha do próprio usuário no primeiro acesso.

    Só atende no primeiro acesso, pois a senha atual não é pedida; fora
    dele responde 403. Quem esqueceu a senha pede a redefinição ao
    administrador, que volta a marcar o primeiro acesso. Revoga os tokens
    do MCP do usuário.
    """
    if not current_user.first_login:
        raise HTTPException(
            status_code=HTTPStatus.FORBIDDEN,
            detail=(
                'A senha já foi definida. Entre novamente com ela ou peça '
                'a redefinição ao administrador.'
            ),
        )

    current_user.first_login = False
    current_user.password = get_password_hash(pwd_schema.new_pwd)
    await revogar_tokens_do_usuario(session, current_user.id)

    await log_user_action(
        session=session,
        user_id=current_user.id,
        action='change-pwd',
        resource='users',
        resource_id=current_user.id,
        before={'first_login': True},
        after={'first_login': False},
    )

    await session.commit()

    return success_response(message='Senha alterada com sucesso')


@router.post(
    '/reset-pwd',
    summary='Redefinir senha de um usuário para a padrão',
    response_model=ApiResponse[None],
    responses={
        HTTPStatus.NOT_FOUND: {
            'model': ApiErrorResponse,
            'description': 'Usuário inexistente ou de outra organização',
        },
    },
)
async def reset_pwd(
    user_id: int,
    session: Session,
    active_org: ActiveOrgOptional,
    current_user: Annotated[User, Depends(require_admin)],
):
    """Volta a senha do militar para a padrão e exige a troca no acesso.

    Exige perfil admin na organização ativa. Revoga os tokens do MCP do
    militar.
    """
    db_user = await session.scalar(select(User).where(User.id == user_id))
    if not db_user:
        # 404 (não 400) para não diferenciar "não existe" de "outra org"
        # — mesmo status do guard abaixo, sem oráculo de enumeração.
        raise HTTPException(
            status_code=HTTPStatus.NOT_FOUND,
            detail='Usuário não encontrado',
        )

    # Admin de unidade só reseta senha de usuário da própria org ativa.
    _ensure_user_in_active_org(db_user, active_org, current_user)

    first_login_before = db_user.first_login
    hashed_password = get_password_hash(Settings().DEFAULT_USER_PASSWORD)
    db_user.first_login = True
    db_user.password = hashed_password
    await revogar_tokens_do_usuario(session, db_user.id)

    first_login_changed = first_login_before is not True

    await log_user_action(
        session=session,
        user_id=current_user.id,
        action='reset-pwd',
        resource='users',
        resource_id=user_id,
        before=(
            {'first_login': first_login_before}
            if first_login_changed
            else None
        ),
        after={'first_login': True} if first_login_changed else None,
    )

    await session.commit()

    return success_response(message='Senha resetada com sucesso')


@router.post(
    '/',
    summary='Criar usuário',
    status_code=HTTPStatus.CREATED,
    response_model=ApiResponse[UserPublic],
    responses={
        HTTPStatus.BAD_REQUEST: {
            'model': ApiErrorResponse,
            'description': (
                'SARAM, ID FAB, CPF, Zimbra ou e-mail pessoal já registrado'
            ),
        },
    },
)
async def create_user(
    payload: UserSchema,
    session: Session,
    active_org: ActiveOrg,
    user: Annotated[User, Depends(permission_checker('users', 'create'))],
):
    """Cadastra um militar na organização ativa, já ativo e com a senha padrão.

    Exige `users.create`. A data da última promoção não é aceita aqui: nasce
    vazia e passa a vir do histórico de promoções.
    """
    # Verifica conflitos de unicidade
    await check_user_conflicts(
        session,
        saram=payload.saram,
        id_fab=payload.id_fab,
        cpf=payload.cpf,
        email_fab=payload.email_fab,
        email_pess=payload.email_pess,
    )

    hashed_password = get_password_hash(Settings().DEFAULT_USER_PASSWORD)

    db_user = User(
        p_g=payload.p_g,
        quadro=payload.quadro,
        esp=payload.esp,
        nome_guerra=payload.nome_guerra,
        nome_completo=payload.nome_completo,
        # Não vem do payload: só o histórico de promoções a preenche.
        ult_promo=None,
        id_fab=payload.id_fab,
        saram=payload.saram,
        cpf=payload.cpf,
        nasc=payload.nasc,
        data_praca=payload.data_praca,
        email_pess=payload.email_pess,
        email_fab=payload.email_fab,
        telefone=payload.telefone,
        # Unidade não vem do payload: o usuário é sempre cadastrado na
        # organização ativa de quem o cria (escopo por org).
        unidade=active_org,
        ant_rel=payload.ant_rel,
        password=hashed_password,
    )

    session.add(db_user)
    await session.flush()
    await session.refresh(db_user)

    await log_user_action(
        session=session,
        user_id=user.id,
        action='create',
        resource='users',
        resource_id=db_user.id,
        before=None,
        after=None,
    )
    await session.commit()
    await session.refresh(db_user, ['posto'])

    return success_response(
        data=UserPublic.model_validate(db_user),
        message='Usuário adicionado com sucesso',
    )


@router.get(
    '/',
    summary='Listar usuários',
    response_model=ApiPaginatedResponse[UserPublic],
)
async def read_users(
    session: Session,
    active_org: ActiveOrgOptional,
    _: Annotated[User, Depends(permission_checker('users', 'view'))],
    search: str | None = None,
    p_g: str | None = None,
    quadro: QuadroEnum | None = None,
    esp: EspecialidadeEnum | None = None,
    active: bool | None = None,
    page: Annotated[int, Query(ge=1)] = 1,
    per_page: Annotated[int, Query(ge=1, le=100)] = 15,
):
    """Lista os usuários por antiguidade, com filtros e paginação.

    Exige `users.view`. Com org ativa, só os da unidade; no contexto Sistema,
    todos.
    """
    offset = (page - 1) * per_page

    base_query = select(User).order_by(
        User.antiguidade,
    )

    # Query de contagem
    count_query = select(func.count()).select_from(User)

    # Aplica filtros
    filters = []

    # Escopo por org ativa: fora do contexto Sistema, lista apenas os
    # usuários da unidade ativa. Sistema (active_org NULL) vê todas as
    # unidades — mesmo padrão dos vínculos em security/roles.py.
    if active_org is not None:
        filters.append(User.unidade == active_org)

    if search:
        # Busca por nome de guerra OU nome completo
        search_term = f'%{search.strip()}%'
        filters.append(
            or_(
                func.unaccent(User.nome_guerra).ilike(
                    func.unaccent(search_term)
                ),
                func.unaccent(User.nome_completo).ilike(
                    func.unaccent(search_term)
                ),
            )
        )

    if p_g:
        # Suporta múltiplos P/G separados por vírgula
        pg_list = [pg.strip() for pg in p_g.split(',') if pg.strip()]
        if len(pg_list) == 1:
            filters.append(User.p_g == pg_list[0])
        elif len(pg_list) > 1:
            filters.append(User.p_g.in_(pg_list))

    if quadro:
        filters.append(User.quadro == quadro.value)

    if esp:
        filters.append(User.esp == esp.value)

    if active is not None:
        filters.append(User.active == active)

    # Aplica todos os filtros
    for f in filters:
        base_query = base_query.where(f)
        count_query = count_query.where(f)

    # Executa count e fetch em paralelo
    total = await session.scalar(count_query) or 0
    users_result = await session.scalars(
        base_query.offset(offset).limit(per_page)
    )
    users = users_result.all()

    return paginated_response(
        items=[UserPublic.model_validate(u) for u in users],
        total=total,
        page=page,
        per_page=per_page,
    )


@router.post(
    '/export',
    summary='Obter dados completos de vários usuários para exportação',
    response_model=ApiResponse[list[UserExport]],
)
async def export_users(
    payload: UserExportRequest,
    session: Session,
    active_org: ActiveOrgOptional,
    user: Annotated[User, Depends(permission_checker('users', 'export'))],
):
    """Hidrata a identidade completa dos militares escolhidos no carrinho.

    O exportador monta a planilha no cliente — ordem das colunas, rótulos e
    formatação são apresentação e ficam lá. Este endpoint só entrega o dado
    que a listagem não carrega, e serve as telas de todos os domínios: toda
    linha de todo domínio tem `user_id`.

    Gate é `users.export`, NUNCA `users.view`: quem trabalha em cartões de
    saúde ou passaportes não tem a listagem de usuários, e exigi-la quebraria
    a exportação justamente nas telas de domínio. O privilégio aqui é "tirar
    PII de identidade do sistema", que não depende da tela de origem.
    """
    # Dedup preservando a ordem do carrinho: id repetido não pode inflar a
    # planilha nem consumir o teto do payload.
    ids = list(dict.fromkeys(payload.ids))

    query = select(User).where(User.id.in_(ids))

    # Escopo por org ativa, igual à listagem. Id de outra unidade é
    # silenciosamente descartado, e não 404: o carrinho é do cliente e um id
    # obsoleto (militar transferido entre a seleção e a exportação) não deve
    # derrubar a planilha inteira. O descarte fica registrado na auditoria.
    if active_org is not None:
        query = query.where(User.unidade == active_org)

    encontrados = {u.id: u for u in (await session.scalars(query)).all()}
    ordenados = [encontrados[i] for i in ids if i in encontrados]

    # A requisição É o evento de auditoria: exportar tira dado pessoal do
    # sistema, e a geração no cliente não deixaria rastro nenhum.
    await log_user_action(
        session=session,
        user_id=user.id,
        action='export',
        resource='users',
        resource_id=None,
        before=None,
        after={
            'solicitados': len(ids),
            'retornados': len(ordenados),
            'org': active_org,
        },
    )
    await session.commit()

    return success_response(
        data=[UserExport.model_validate(u) for u in ordenados]
    )


@router.get(
    '/{user_id}', summary='Obter usuário', response_model=ApiResponse[UserFull]
)
async def get_user(
    user_id: int,
    request: Request,
    session: Session,
    active_org: ActiveOrgOptional,
    user: CurrentUser,
):
    query = select(User).where(User.id == user_id)
    db_user = await session.scalar(query)

    if not db_user:
        raise HTTPException(
            status_code=HTTPStatus.NOT_FOUND, detail='Usuário não encontrado'
        )

    _ensure_user_in_active_org(db_user, active_org, user)

    await ensure_org_permission_or_owner(
        user, session, active_org, 'users', 'view', db_user.id, request=request
    )

    return success_response(data=UserFull.model_validate(db_user))


@router.put(
    '/{user_id}',
    summary='Atualizar usuário',
    response_model=ApiResponse[UserFull],
    responses={
        HTTPStatus.BAD_REQUEST: {
            'model': ApiErrorResponse,
            'description': (
                'SARAM, ID FAB, CPF, Zimbra ou e-mail pessoal já registrado; '
                'tentativa de desativar o próprio usuário'
            ),
        },
        HTTPStatus.NOT_FOUND: {
            'model': ApiErrorResponse,
            'description': 'Usuário inexistente ou de outra organização',
        },
    },
)
async def update_user(
    user_id: int,
    user_patch: UserUpdate,
    request: Request,
    session: Session,
    active_org: ActiveOrgOptional,
    user: CurrentUser,
):
    """Atualiza só os campos enviados do cadastro de um militar.

    Exige `users.update` ou ser o próprio militar. `ult_promo` é ignorada:
    vem do histórico de promoções. Desativar o usuário desativa também os
    vínculos de tripulante dele em todas as unidades; reativar não os
    devolve. A mudança fica registrada no histórico do cadastro.
    """
    db_user = await session.scalar(select(User).where(User.id == user_id))

    if not db_user:
        raise HTTPException(
            status_code=HTTPStatus.NOT_FOUND, detail='Usuário não encontrado'
        )

    _ensure_user_in_active_org(db_user, active_org, user)

    await ensure_org_permission_or_owner(
        user,
        session,
        active_org,
        'users',
        'update',
        db_user.id,
        request=request,
    )

    patch = user_patch.model_dump(exclude_unset=True)

    if patch.get('active') is False and db_user.id == user.id:
        raise HTTPException(
            status_code=HTTPStatus.BAD_REQUEST,
            detail='Não é possível desativar o próprio usuário',
        )

    # Verifica conflitos apenas para os campos presentes na atualização
    conflict_keys = {
        k: patch[k]
        for k in ('saram', 'id_fab', 'cpf', 'email_fab', 'email_pess')
        if k in patch
    }
    if conflict_keys:
        await check_user_conflicts(
            session,
            exclude_user_id=user_id,
            **conflict_keys,
        )

    # Captura o estado ANTES da atualização
    before_patch: dict = {}
    for key in patch.keys():
        value = getattr(db_user, key)
        if isinstance(value, (datetime, date)):
            before_patch[key] = value.isoformat()
        else:
            before_patch[key] = value

    # Aplica a atualização no objeto
    for key, value in patch.items():
        setattr(db_user, key, value)

    # Invariante: User.active=False ⇒ Tripulante.active=False em toda
    # unidade. O User é diretório global; desativá-lo cascateia para os
    # vínculos operacionais de todas as UAEs, evitando o estado órfão
    # invisível (user inativo + tripulante ativo) que sumiria das telas
    # de quads/escala sem deixar onde corrigir o flag.
    if patch.get('active') is False:
        await session.execute(
            update(Tripulante)
            .where(
                Tripulante.user_id == user_id,
                Tripulante.active.is_(True),
            )
            .values(active=False)
        )

    # Prepara o estado DEPOIS da atualização para o log
    after_patch: dict = {}
    for key, value in patch.items():
        if isinstance(value, (datetime, date)):
            after_patch[key] = value.isoformat()
        else:
            after_patch[key] = value

    await log_user_action(
        session=session,
        user_id=user.id,
        action='patch',
        resource='users',
        resource_id=user_id,
        before=before_patch,
        after=after_patch,
    )

    await session.commit()
    await session.refresh(db_user, ['posto'])

    return success_response(
        data=UserFull.model_validate(db_user),
        message='Usuário atualizado com sucesso',
    )


@router.delete(
    '/{user_id}', summary='Excluir usuário', response_model=ApiResponse[None]
)
async def delete_user(
    user_id: int,
    session: Session,
    active_org: ActiveOrgOptional,
    user: Annotated[User, Depends(permission_checker('users', 'delete'))],
):
    db_user = await session.scalar(select(User).where(User.id == user_id))

    if not db_user:
        raise HTTPException(
            status_code=HTTPStatus.NOT_FOUND, detail='Usuário não encontrado'
        )

    _ensure_user_in_active_org(db_user, active_org, user)

    if db_user.id == user.id:
        raise HTTPException(
            status_code=HTTPStatus.BAD_REQUEST,
            detail='Não é possível deletar o próprio usuário',
        )

    await log_user_action(
        session=session,
        user_id=user.id,
        action='delete',
        resource='users',
        resource_id=db_user.id,
    )

    try:
        await session.delete(db_user)
        await session.commit()
    except IntegrityError:
        await session.rollback()
        raise HTTPException(
            status_code=HTTPStatus.CONFLICT,
            detail=(
                'Não é possível excluir o usuário pois ele está'
                ' vinculado a outros registros do sistema'
            ),
        )

    return success_response(message='Usuário deletado com sucesso')


@router.get(
    '/{user_id}/logs',
    summary='Listar alterações de um usuário',
    response_model=ApiResponse[list[UserActionLogOut]],
    dependencies=[Depends(permission_checker('users', 'view'))],
)
async def get_user_logs(
    user_id: int,
    session: Session,
    active_org: ActiveOrgOptional,
):
    """Trilha de auditoria de um usuário (aba histórico do cadastro).

    Endpoint do domínio, e não o genérico `/logs/user-actions`: `before` e
    `after` carregam dado pessoal de cadastro, então a leitura passa pelo
    gate 'users.view' — sem a exceção de dono do `GET /{user_id}`. Ver o
    próprio histórico também exige a permissão: sem `users.view`, o dono não
    tem acesso à trilha do próprio cadastro, por decisão (o `user_id` do
    genérico filtra o AUTOR da ação, não o que outros fizeram no cadastro).

    O gate autoriza a AÇÃO, não o ALVO: fora do contexto Sistema
    (`active_org` NULL), o usuário é escopado à unidade ativa.
    """
    query = select(User.id).where(User.id == user_id)
    if active_org is not None:
        query = query.where(User.unidade == active_org)

    if not await session.scalar(query):
        raise HTTPException(
            status_code=HTTPStatus.NOT_FOUND, detail='Usuário não encontrado'
        )

    logs = await session.scalars(
        select(UserActionLog)
        .where(
            UserActionLog.resource == 'users',
            UserActionLog.resource_id == user_id,
        )
        .order_by(UserActionLog.timestamp.desc(), UserActionLog.id.desc())
    )

    return success_response(data=list(logs.all()))


@router.get(
    '/{user_id}/promocoes',
    summary='Listar promoções de um usuário',
    response_model=ApiResponse[list[UserPromoPublic]],
)
async def list_user_promos(
    user_id: int,
    request: Request,
    session: Session,
    active_org: ActiveOrgOptional,
    user: CurrentUser,
):
    db_user = await session.scalar(select(User).where(User.id == user_id))
    if not db_user:
        raise HTTPException(
            status_code=HTTPStatus.NOT_FOUND, detail='Usuário não encontrado'
        )

    _ensure_user_in_active_org(db_user, active_org, user)

    await ensure_org_permission_or_owner(
        user, session, active_org, 'users', 'view', user_id, request=request
    )

    promos = await session.scalars(
        select(UserPromo)
        .where(UserPromo.user_id == user_id)
        .order_by(UserPromo.data_promo.desc(), UserPromo.id.desc())
    )

    return success_response(
        data=[UserPromoPublic.model_validate(p) for p in promos.all()]
    )


@router.post(
    '/{user_id}/promocoes',
    summary='Registrar promoção de um usuário',
    status_code=HTTPStatus.CREATED,
    response_model=ApiResponse[UserPromoPublic],
    responses={
        HTTPStatus.BAD_REQUEST: {
            'model': ApiErrorResponse,
            'description': (
                'Data futura ou já usada em outra promoção; graduação '
                'inválida, já registrada ou fora da ordem crescente do '
                'histórico'
            ),
        },
        HTTPStatus.NOT_FOUND: {
            'model': ApiErrorResponse,
            'description': 'Usuário inexistente ou de outra organização',
        },
    },
)
async def create_user_promo(
    user_id: int,
    payload: UserPromoCreate,
    session: Session,
    active_org: ActiveOrgOptional,
    user: Annotated[User, Depends(permission_checker('users', 'update'))],
):
    """Registra uma promoção no histórico de carreira de um militar.

    Exige `users.update`. Aceita lançamento retroativo. Efeito colateral: a
    data da última promoção do cadastro passa a ser a mais recente do
    histórico. O posto atual não muda; atualize-o no cadastro.
    """
    # Trava antes de ler o histórico: serializa lançamentos e exclusões do
    # mesmo militar, que gravam `ult_promo`.
    db_user = await session.scalar(
        select(User)
        .where(User.id == user_id)
        .with_for_update(key_share=True)
        .execution_options(populate_existing=True)
    )
    if not db_user:
        raise HTTPException(
            status_code=HTTPStatus.NOT_FOUND, detail='Usuário não encontrado'
        )

    _ensure_user_in_active_org(db_user, active_org, user)

    _ensure_promo_nao_futura(payload.data_promo)

    await validate_promo_hierarchy(
        session, user_id, payload.p_g, payload.data_promo
    )

    db_promo = UserPromo(
        user_id=user_id,
        p_g=payload.p_g,
        data_promo=payload.data_promo,
    )
    session.add(db_promo)
    await session.flush()
    await sincronizar_ult_promo(session, db_user, user.id)

    await log_user_action(
        session=session,
        user_id=user.id,
        action='create',
        resource='user_promo',
        resource_id=db_promo.id,
        before=None,
        after={
            'user_id': user_id,
            'p_g': payload.p_g.value,
            'data_promo': payload.data_promo.isoformat(),
        },
    )

    await session.commit()
    await session.refresh(db_promo, ['posto'])

    return success_response(
        data=UserPromoPublic.model_validate(db_promo),
        message='Promoção registrada com sucesso',
    )


@router.delete(
    '/{user_id}/promocoes/{promo_id}',
    summary='Excluir promoção de um usuário',
    response_model=ApiResponse[None],
    responses={
        HTTPStatus.NOT_FOUND: {
            'model': ApiErrorResponse,
            'description': (
                'Usuário ou promoção inexistente, ou de outra organização'
            ),
        },
    },
)
async def delete_user_promo(
    user_id: int,
    promo_id: int,
    session: Session,
    active_org: ActiveOrgOptional,
    user: Annotated[User, Depends(permission_checker('users', 'update'))],
):
    """Exclui em definitivo uma promoção do histórico de um militar.

    Exige `users.update`. Efeito colateral: a data da última promoção do
    cadastro passa a ser a mais recente que restar, ou fica vazia. O posto
    atual não muda.
    """
    # Trava antes de ler o histórico: serializa lançamentos e exclusões do
    # mesmo militar, que gravam `ult_promo`.
    db_user = await session.scalar(
        select(User)
        .where(User.id == user_id)
        .with_for_update(key_share=True)
        .execution_options(populate_existing=True)
    )
    if not db_user:
        raise HTTPException(
            status_code=HTTPStatus.NOT_FOUND, detail='Usuário não encontrado'
        )

    _ensure_user_in_active_org(db_user, active_org, user)

    db_promo = await session.scalar(
        select(UserPromo).where(
            UserPromo.id == promo_id, UserPromo.user_id == user_id
        )
    )
    if not db_promo:
        raise HTTPException(
            status_code=HTTPStatus.NOT_FOUND,
            detail='Promoção não encontrada',
        )

    await log_user_action(
        session=session,
        user_id=user.id,
        action='delete',
        resource='user_promo',
        resource_id=promo_id,
        before={
            'user_id': user_id,
            'p_g': db_promo.p_g,
            'data_promo': db_promo.data_promo.isoformat(),
        },
        after=None,
    )

    await session.delete(db_promo)
    await session.flush()
    await sincronizar_ult_promo(session, db_user, user.id)
    await session.commit()

    return success_response(message='Promoção removida com sucesso')
