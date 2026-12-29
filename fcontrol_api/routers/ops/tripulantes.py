import re
from datetime import date
from http import HTTPStatus
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import and_
from sqlalchemy import func as sql_func
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.future import select

from fcontrol_api.database import get_session
from fcontrol_api.models.security.logs import UserActionLog
from fcontrol_api.models.shared.aeronaves import ProjetoAnv, TenantProjeto
from fcontrol_api.models.shared.funcoes import FuncaoUae
from fcontrol_api.models.shared.posto_grad import PostoGrad
from fcontrol_api.models.shared.tripulantes import Tripulante
from fcontrol_api.models.shared.users import User
from fcontrol_api.schemas.logs import UserActionLogOut
from fcontrol_api.schemas.ops.tripulantes import (
    BaseTrip,
    TripCreate,
    TripSchema,
    TripUpdate,
    TripWithFunc,
)
from fcontrol_api.schemas.response import ApiPaginatedResponse, ApiResponse
from fcontrol_api.security import (
    ActiveOrg,
    get_current_user,
    permission_checker,
)
from fcontrol_api.services.logs import log_user_action
from fcontrol_api.utils.responses import paginated_response, success_response

Session = Annotated[AsyncSession, Depends(get_session)]
CurrentUser = Annotated[User, Depends(get_current_user)]

router = APIRouter(prefix='/trips', tags=['trips'])

# Teto de paginação. Cobrado na assinatura (`Query(ge=..., le=...)`), e não
# com `min`/`max` no corpo: valor fora da faixa devolve 422 em vez de ser
# corrigido em silêncio, e a faixa aparece no OpenAPI. Sem o piso,
# `per_page=0` estourava `ZeroDivisionError` (500) em `paginated_response`.
MAX_PER_PAGE = 100

ViewTrip = Depends(permission_checker('ops.tripulantes', 'view'))
CreateTrip = Depends(permission_checker('ops.tripulantes', 'create'))
UpdateTrip = Depends(permission_checker('ops.tripulantes', 'update'))


@router.post(
    '/',
    summary='Criar tripulante',
    status_code=HTTPStatus.CREATED,
    response_model=ApiResponse[TripSchema],
)
async def create_trip(
    trip: TripCreate,
    session: Session,
    active_org: ActiveOrg,
    user: Annotated[User, CreateTrip],
):
    db_trig = await session.scalar(
        select(Tripulante).where(
            (Tripulante.trig == trip.trig) & (Tripulante.uae == active_org)
        )
    )

    if db_trig:
        raise HTTPException(
            status_code=HTTPStatus.BAD_REQUEST,
            detail='Trigrama já registrado',
        )

    db_trip = await session.scalar(
        select(Tripulante).where(
            (Tripulante.user_id == trip.user_id)
            & (Tripulante.uae == active_org)
        )
    )

    if db_trip:
        raise HTTPException(
            status_code=HTTPStatus.BAD_REQUEST,
            detail='Tripulante já registrado',
        )

    # `tripulantes.func` é FK para `funcoes.cod`, mas o conjunto válido é o
    # que a unidade opera (funcoes_uae) — mesmo racional do `proj`.
    func_autorizada = await session.scalar(
        select(FuncaoUae.id).where(
            FuncaoUae.uae == active_org,
            FuncaoUae.func_cod == trip.func,
            FuncaoUae.active.is_(True),
        )
    )
    if not func_autorizada:
        raise HTTPException(
            status_code=HTTPStatus.BAD_REQUEST,
            detail='Função não operada pela organização',
        )

    # `tripulantes.proj` é FK para `projetos_anvs.modelo` e a org só opera
    # os projetos associados em tenant_projetos. Projeto de simulador é
    # frota, não habilitação: não se atribui a tripulante.
    proj_is_sim = await session.scalar(
        select(ProjetoAnv.is_sim)
        .join(TenantProjeto, TenantProjeto.projeto == ProjetoAnv.id_projeto)
        .where(
            TenantProjeto.uae == active_org,
            ProjetoAnv.modelo == trip.proj,
        )
    )
    if proj_is_sim is None:
        raise HTTPException(
            status_code=HTTPStatus.BAD_REQUEST,
            detail='Projeto não disponível para a organização',
        )
    if proj_is_sim:
        raise HTTPException(
            status_code=HTTPStatus.BAD_REQUEST,
            detail='Projeto de simulador não pode ser atribuído a tripulante',
        )

    tripulante = Tripulante(
        user_id=trip.user_id,
        trig=trip.trig,
        active=trip.active,
        uae=active_org,
        func=trip.func,
        oper=trip.oper,
        proj=trip.proj,
        data_op=trip.data_op,
    )

    session.add(tripulante)
    await session.flush()

    await log_user_action(
        session=session,
        user_id=user.id,
        action='create',
        resource='ops.tripulantes',
        resource_id=tripulante.id,
        after={
            'user_id': tripulante.user_id,
            'trig': tripulante.trig,
            'active': tripulante.active,
            'func': tripulante.func,
            'oper': tripulante.oper,
            'proj': tripulante.proj,
            'data_op': (
                tripulante.data_op.isoformat() if tripulante.data_op else None
            ),
        },
    )

    await session.commit()
    await session.refresh(tripulante)

    return success_response(
        data=TripSchema.model_validate(tripulante),
        message='Tripulante adicionado com sucesso',
    )


@router.get(
    '/me',
    summary='Obter o tripulante do próprio usuário',
    status_code=HTTPStatus.OK,
    response_model=ApiResponse[TripWithFunc],
)
async def get_my_trip(
    session: Session,
    active_org: ActiveOrg,
    current_user: CurrentUser,
):
    """
    Retorna o tripulante do usuário autenticado.

    SEM gate de permissão de propósito: é a rota que o FatBird consome
    (`services/api/routes/trip.ts`), e lá o tripulante entra sem role
    nenhuma — exigir `ops.tripulantes.view` trancaria o portal inteiro.
    A rota já se escopa sozinha: só devolve o vínculo do próprio
    `current_user` na org ativa. As demais rotas de leitura deste router
    (listagem, detalhe, user-ids) são gateadas.
    """
    trip = await session.scalar(
        select(Tripulante).where(
            Tripulante.user_id == current_user.id,
            Tripulante.uae == active_org,
        )
    )

    if not trip:
        raise HTTPException(
            status_code=HTTPStatus.NOT_FOUND,
            detail='Tripulante não encontrado para este usuário',
        )

    return success_response(data=TripWithFunc.model_validate(trip))


@router.get(
    '/user-ids',
    summary='Listar IDs de usuário de todos os tripulantes',
    status_code=HTTPStatus.OK,
    response_model=ApiResponse[list[int]],
    dependencies=[ViewTrip],
)
async def get_trip_user_ids(session: Session, active_org: ActiveOrg):
    """Retorna os user_ids de todos os tripulantes da UAE."""
    result = await session.scalars(
        select(Tripulante.user_id).where(Tripulante.uae == active_org)
    )
    return success_response(data=list(result.all()))


@router.get(
    '/{id}',
    summary='Obter tripulante',
    status_code=HTTPStatus.OK,
    response_model=ApiResponse[TripWithFunc],
    dependencies=[ViewTrip],
)
async def get_trip(
    id: int,
    session: Session,
    active_org: ActiveOrg,
):
    trip = await session.scalar(
        select(Tripulante).where(
            Tripulante.id == id, Tripulante.uae == active_org
        )
    )

    if not trip:
        raise HTTPException(
            status_code=HTTPStatus.NOT_FOUND,
            detail='Tripulante não encontrado',
        )

    return success_response(data=TripWithFunc.model_validate(trip))


@router.get(
    '/{id}/logs',
    summary='Listar alterações de um tripulante',
    status_code=HTTPStatus.OK,
    response_model=ApiResponse[list[UserActionLogOut]],
    dependencies=[ViewTrip],
)
async def get_trip_logs(
    id: int,
    session: Session,
    active_org: ActiveOrg,
):
    """Trilha de auditoria de um tripulante (aba histórico do detalhe).

    Endpoint do domínio, e não o genérico `/logs/user-actions`: o genérico
    é restrito a admin de sistema. Mesmo gate do detalhe
    ('ops.tripulantes.view') e mesmo escopo: o tripulante é da org ativa.
    """
    trip = await session.scalar(
        select(Tripulante.id).where(
            Tripulante.id == id, Tripulante.uae == active_org
        )
    )

    if not trip:
        raise HTTPException(
            status_code=HTTPStatus.NOT_FOUND,
            detail='Tripulante não encontrado',
        )

    logs = await session.scalars(
        select(UserActionLog)
        .where(
            UserActionLog.resource == 'ops.tripulantes',
            UserActionLog.resource_id == id,
        )
        .order_by(UserActionLog.timestamp.desc(), UserActionLog.id.desc())
    )

    return success_response(data=list(logs.all()))


@router.get(
    '/',
    summary='Listar tripulantes',
    status_code=HTTPStatus.OK,
    response_model=ApiPaginatedResponse[TripWithFunc],
    dependencies=[ViewTrip],
)
async def list_trips(
    session: Session,
    active_org: ActiveOrg,
    active: bool = True,
    include_inactive: bool = False,
    page: Annotated[int, Query(ge=1)] = 1,
    per_page: Annotated[int, Query(ge=1, le=MAX_PER_PAGE)] = 10,
    search: str | None = None,
    p_g: str | None = None,
    func: str | None = None,
    oper: str | None = None,
):
    """Lista tripulantes da organização ativa, paginados.

    `include_inactive=true` devolve ativos e inativos e ignora `active`.
    `search` casa por trecho do trigrama, nome de guerra, nome completo ou
    número da identidade (este aceita ponto, hífen e espaço).
    """
    # Query base para filtrar IDs
    filter_query = (
        select(Tripulante.id)
        .join(User)
        .join(PostoGrad)
        .where(
            Tripulante.uae == active_org,
        )
    )

    # Relatorios historicos incluem todos os vinculos, mesmo de usuarios
    # desativados. Listagens operacionais preservam o filtro existente.
    if not include_inactive:
        filter_query = filter_query.where(
            User.active, Tripulante.active == active
        )

    # Filtro de busca por nome/trigrama/identidade
    if search:
        search_term = search.lower()
        criterio = (
            sql_func.unaccent(Tripulante.trig).ilike(
                sql_func.unaccent(f'%{search_term}%')
            )
            | sql_func.unaccent(User.nome_guerra).ilike(
                sql_func.unaccent(f'%{search_term}%')
            )
            | sql_func.unaccent(User.nome_completo).ilike(
                sql_func.unaccent(f'%{search_term}%')
            )
        )
        # Só quando sobra apenas dígito: termo de texto ou pontuação viraria
        # '%%' e casaria com todo mundo
        digitos = re.sub(r'[\s.-]', '', search)
        if digitos.isdigit():
            criterio |= User.id_fab.contains(digitos)
        filter_query = filter_query.where(criterio)

    # Filtro por posto/graduação
    if p_g:
        p_g_list = [pg.strip() for pg in p_g.split(',') if pg.strip()]
        if p_g_list:
            filter_query = filter_query.where(User.p_g.in_(p_g_list))

    # Filtro por função (coluna direta em tripulantes)
    if func:
        func_list = [f.strip() for f in func.split(',') if f.strip()]
        if func_list:
            filter_query = filter_query.where(Tripulante.func.in_(func_list))

    # Filtro por operacionalidade (coluna direta em tripulantes)
    if oper:
        oper_list = [o.strip() for o in oper.split(',') if o.strip()]
        if oper_list:
            filter_query = filter_query.where(Tripulante.oper.in_(oper_list))

    # Subconsulta com os IDs filtrados
    filtered_ids = filter_query.subquery()

    # Contagem total
    count_query = select(sql_func.count()).select_from(filtered_ids)
    total = await session.scalar(count_query) or 0

    # Query principal para buscar tripulantes com ordenação e paginação
    order = [
        PostoGrad.ant.asc(),
        User.ult_promo.asc().nulls_first(),
        sql_func.coalesce(User.ant_rel, 0).asc(),
    ]
    if include_inactive:
        order.insert(0, and_(User.active, Tripulante.active).desc())
    order.append(Tripulante.id.asc())
    main_query = (
        select(Tripulante)
        .join(User)
        .join(PostoGrad)
        .where(Tripulante.id.in_(select(filtered_ids.c.id)))
        .order_by(*order)
        .offset((page - 1) * per_page)
        .limit(per_page)
    )

    trips = await session.scalars(main_query)
    items = trips.all()

    return paginated_response(
        items=list(items),
        total=total,
        page=page,
        per_page=per_page,
    )


@router.put(
    '/{id}',
    summary='Atualizar tripulante (todos os campos)',
    status_code=HTTPStatus.OK,
    response_model=ApiResponse[TripSchema],
)
async def update_trip(
    id: int,
    trip: BaseTrip,
    session: Session,
    active_org: ActiveOrg,
    user: Annotated[User, UpdateTrip],
):
    query = select(Tripulante).where(
        Tripulante.id == id, Tripulante.uae == active_org
    )

    trip_search = await session.scalar(query)

    if not trip_search:
        raise HTTPException(
            status_code=HTTPStatus.NOT_FOUND,
            detail='Tripulante não encontrado',
        )

    db_trig = await session.scalar(
        select(Tripulante).where(
            (Tripulante.trig == trip.trig)
            & (Tripulante.uae == trip_search.uae)
            & (Tripulante.id != id)
        )
    )

    if db_trig:
        raise HTTPException(
            status_code=HTTPStatus.BAD_REQUEST,
            detail='Trigrama já registrado',
        )

    func_autorizada = await session.scalar(
        select(FuncaoUae.id).where(
            FuncaoUae.uae == active_org,
            FuncaoUae.func_cod == trip.func,
            FuncaoUae.active.is_(True),
        )
    )
    if not func_autorizada:
        raise HTTPException(
            status_code=HTTPStatus.BAD_REQUEST,
            detail='Função não operada pela organização',
        )

    proj_is_sim = await session.scalar(
        select(ProjetoAnv.is_sim)
        .join(TenantProjeto, TenantProjeto.projeto == ProjetoAnv.id_projeto)
        .where(
            TenantProjeto.uae == active_org,
            ProjetoAnv.modelo == trip.proj,
        )
    )
    if proj_is_sim is None:
        raise HTTPException(
            status_code=HTTPStatus.BAD_REQUEST,
            detail='Projeto não disponível para a organização',
        )
    if proj_is_sim:
        raise HTTPException(
            status_code=HTTPStatus.BAD_REQUEST,
            detail='Projeto de simulador não pode ser atribuído a tripulante',
        )

    before_patch: dict = {}
    after_patch: dict = {}
    for field in ('trig', 'active', 'func', 'oper', 'proj', 'data_op'):
        old_value = getattr(trip_search, field)
        new_value = getattr(trip, field)
        if old_value == new_value:
            continue
        before_patch[field] = (
            old_value.isoformat() if isinstance(old_value, date) else old_value
        )
        after_patch[field] = (
            new_value.isoformat() if isinstance(new_value, date) else new_value
        )

    # PUT com payload identico ao persistido nao e alteracao: sem esta
    # guarda o historico ganharia uma entrada de diff vazio.
    if after_patch:
        await log_user_action(
            session=session,
            user_id=user.id,
            action='patch',
            resource='ops.tripulantes',
            resource_id=trip_search.id,
            before=before_patch,
            after=after_patch,
        )

    trip_search.active = trip.active
    trip_search.trig = trip.trig
    trip_search.func = trip.func
    trip_search.oper = trip.oper
    trip_search.proj = trip.proj
    trip_search.data_op = trip.data_op

    await session.commit()
    await session.refresh(trip_search)

    return success_response(
        data=TripSchema.model_validate(trip_search),
        message='Tripulante atualizado com sucesso',
    )


@router.patch(
    '/{id}',
    summary='Atualizar tripulante (só os campos enviados)',
    status_code=HTTPStatus.OK,
    response_model=ApiResponse[TripSchema],
)
async def patch_trip(
    id: int,
    trip: TripUpdate,
    session: Session,
    active_org: ActiveOrg,
    user: Annotated[User, UpdateTrip],
):
    query = select(Tripulante).where(
        Tripulante.id == id, Tripulante.uae == active_org
    )

    trip_search = await session.scalar(query)

    if not trip_search:
        raise HTTPException(
            status_code=HTTPStatus.NOT_FOUND,
            detail='Tripulante não encontrado',
        )

    patch = trip.model_dump(exclude_unset=True)

    # "data_op obrigatório quando oper != 'al'" precisa do valor
    # efetivo pós-merge (body ∪ persistido): alterar só `oper` para
    # 'op' sem `data_op` no body é inválido mesmo que `data_op` já
    # esteja preenchido no registro, e vice-versa.
    effective_oper = patch.get('oper', trip_search.oper)
    effective_data_op = patch.get('data_op', trip_search.data_op)
    if effective_oper != 'al' and effective_data_op is None:
        raise HTTPException(
            status_code=HTTPStatus.BAD_REQUEST,
            detail='Data operacional é obrigatória para não-alunos',
        )

    if 'trig' in patch:
        db_trig = await session.scalar(
            select(Tripulante).where(
                (Tripulante.trig == patch['trig'])
                & (Tripulante.uae == trip_search.uae)
                & (Tripulante.id != id)
            )
        )

        if db_trig:
            raise HTTPException(
                status_code=HTTPStatus.BAD_REQUEST,
                detail='Trigrama já registrado',
            )

    if 'func' in patch:
        func_autorizada = await session.scalar(
            select(FuncaoUae.id).where(
                FuncaoUae.uae == active_org,
                FuncaoUae.func_cod == patch['func'],
                FuncaoUae.active.is_(True),
            )
        )
        if not func_autorizada:
            raise HTTPException(
                status_code=HTTPStatus.BAD_REQUEST,
                detail='Função não operada pela organização',
            )

    if 'proj' in patch:
        proj_is_sim = await session.scalar(
            select(ProjetoAnv.is_sim)
            .join(
                TenantProjeto,
                TenantProjeto.projeto == ProjetoAnv.id_projeto,
            )
            .where(
                TenantProjeto.uae == active_org,
                ProjetoAnv.modelo == patch['proj'],
            )
        )
        if proj_is_sim is None:
            raise HTTPException(
                status_code=HTTPStatus.BAD_REQUEST,
                detail='Projeto não disponível para a organização',
            )
        if proj_is_sim:
            raise HTTPException(
                status_code=HTTPStatus.BAD_REQUEST,
                detail=(
                    'Projeto de simulador não pode ser atribuído a tripulante'
                ),
            )

    before_patch: dict = {}
    after_patch: dict = {}
    for field, new_value in patch.items():
        old_value = getattr(trip_search, field)
        if old_value == new_value:
            continue
        before_patch[field] = (
            old_value.isoformat() if isinstance(old_value, date) else old_value
        )
        after_patch[field] = (
            new_value.isoformat() if isinstance(new_value, date) else new_value
        )

    # Campo reenviado com o mesmo valor nao e alteracao: sem esta
    # guarda o historico ganharia uma entrada de diff vazio.
    if after_patch:
        await log_user_action(
            session=session,
            user_id=user.id,
            action='patch',
            resource='ops.tripulantes',
            resource_id=trip_search.id,
            before=before_patch,
            after=after_patch,
        )

    for field, value in patch.items():
        setattr(trip_search, field, value)

    await session.commit()
    await session.refresh(trip_search)

    return success_response(
        data=TripSchema.model_validate(trip_search),
        message='Tripulante atualizado com sucesso',
    )
