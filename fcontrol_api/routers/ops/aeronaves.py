from http import HTTPStatus
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.future import select

from fcontrol_api.database import get_session
from fcontrol_api.models.shared.aeronaves import (
    Aeronave,
    ProjetoAnv,
    TenantProjeto,
)
from fcontrol_api.models.shared.users import User
from fcontrol_api.schemas.ops.aeronave import (
    AeronaveCreate,
    AeronavePublic,
    AeronaveUpdate,
    ProjetoAnvOut,
)
from fcontrol_api.schemas.response import (
    ApiPaginatedResponse,
    ApiResponse,
)
from fcontrol_api.security import (
    ActiveOrg,
    get_current_user,
    permission_checker,
)
from fcontrol_api.utils.responses import (
    paginated_response,
    success_response,
)

Session = Annotated[AsyncSession, Depends(get_session)]

router = APIRouter(prefix='/aeronaves', tags=['aeronaves'])

# Teto de paginação. Cobrado na assinatura (`Query(ge=..., le=...)`), e não
# com `min`/`max` no corpo: valor fora da faixa devolve 422 em vez de ser
# corrigido em silêncio, e a faixa aparece no OpenAPI. Sem o piso,
# `per_page=0` estourava `ZeroDivisionError` (500) em `paginated_response`.
MAX_PER_PAGE = 100


def _projetos_da_org(active_org: str):
    """Subquery com os projetos operados pela org ativa."""
    return select(TenantProjeto.projeto).where(TenantProjeto.uae == active_org)


@router.post(
    '/',
    summary='Criar aeronave',
    status_code=HTTPStatus.CREATED,
    response_model=ApiResponse[AeronavePublic],
)
async def create_aeronave(
    aeronave: AeronaveCreate,
    session: Session,
    active_org: ActiveOrg,
    _: Annotated[User, Depends(permission_checker('ops.aeronaves', 'create'))],
):
    db_aeronave = await session.scalar(
        select(Aeronave).where(Aeronave.matricula == aeronave.matricula)
    )

    if db_aeronave:
        raise HTTPException(
            status_code=HTTPStatus.CONFLICT,
            detail='Aeronave com esta matrícula já existe',
        )

    # O projeto precisa ser operado pela org ativa. A marca de simulador é
    # dele: o `is_sim` do corpo é ignorado.
    autorizado = await session.scalar(
        _projetos_da_org(active_org).where(
            TenantProjeto.projeto == aeronave.projeto
        )
    )
    if not autorizado:
        raise HTTPException(
            status_code=HTTPStatus.BAD_REQUEST,
            detail='Projeto não disponível para a organização',
        )

    new_aeronave = Aeronave(
        matricula=aeronave.matricula,
        active=aeronave.active,
        sit=aeronave.sit,
        obs=aeronave.obs,
        projeto=aeronave.projeto,
    )

    session.add(new_aeronave)
    # A checagem acima não é atômica com o INSERT: dois POSTs simultâneos
    # passam por ela e o segundo viola a PK. Mesmo 409 do caminho sequencial.
    try:
        await session.commit()
    except IntegrityError:
        await session.rollback()
        raise HTTPException(
            status_code=HTTPStatus.CONFLICT,
            detail='Aeronave com esta matrícula já existe',
        )
    await session.refresh(new_aeronave)

    return success_response(
        data=AeronavePublic.model_validate(new_aeronave),
        message='Aeronave cadastrada com sucesso',
    )


@router.get(
    '/',
    summary='Listar aeronaves da frota da organização',
    status_code=HTTPStatus.OK,
    response_model=ApiPaginatedResponse[AeronavePublic],
    dependencies=[Depends(get_current_user)],
)
async def list_aeronaves(
    session: Session,
    active_org: ActiveOrg,
    sit: str | None = None,
    active: bool | None = None,
    is_sim: bool | None = None,
    page: Annotated[int, Query(ge=1)] = 1,
    per_page: Annotated[int, Query(ge=1, le=MAX_PER_PAGE)] = 100,
):
    offset = (page - 1) * per_page

    base_query = select(Aeronave).order_by(Aeronave.matricula)
    count_query = select(func.count()).select_from(Aeronave)

    # Escopo por org: só a frota dos projetos operados pela org ativa.
    filters = [Aeronave.projeto.in_(_projetos_da_org(active_org))]

    if sit:
        sit_list = [s.strip() for s in sit.split(',') if s.strip()]
        if len(sit_list) == 1:
            filters.append(Aeronave.sit == sit_list[0])
        elif len(sit_list) > 1:
            filters.append(Aeronave.sit.in_(sit_list))

    if active is not None:
        filters.append(Aeronave.active == active)

    if is_sim is not None:
        # A marca de simulador é do projeto.
        filters.append(
            Aeronave.projeto.in_(
                select(ProjetoAnv.id_projeto).where(
                    ProjetoAnv.is_sim == is_sim
                )
            )
        )

    for f in filters:
        base_query = base_query.where(f)
        count_query = count_query.where(f)

    total = await session.scalar(count_query) or 0
    result = await session.scalars(base_query.offset(offset).limit(per_page))
    aeronaves = result.all()

    return paginated_response(
        items=[AeronavePublic.model_validate(a) for a in aeronaves],
        total=total,
        page=page,
        per_page=per_page,
    )


@router.get(
    '/projetos',
    summary='Listar projetos de aeronave operados pela organização',
    status_code=HTTPStatus.OK,
    response_model=ApiResponse[list[ProjetoAnvOut]],
    dependencies=[Depends(get_current_user)],
)
async def list_org_projetos(session: Session, active_org: ActiveOrg):
    """Projetos operados pela org ativa (opções do formulário)."""
    rows = await session.execute(
        select(ProjetoAnv.id_projeto, ProjetoAnv.modelo, ProjetoAnv.is_sim)
        .join(TenantProjeto, TenantProjeto.projeto == ProjetoAnv.id_projeto)
        .where(TenantProjeto.uae == active_org)
        .order_by(ProjetoAnv.modelo)
    )
    return success_response(
        data=[
            ProjetoAnvOut(
                id_projeto=r.id_projeto, modelo=r.modelo, is_sim=r.is_sim
            )
            for r in rows
        ],
    )


@router.get(
    '/{matricula}',
    summary='Obter aeronave pela matrícula',
    status_code=HTTPStatus.OK,
    response_model=ApiResponse[AeronavePublic],
    dependencies=[Depends(get_current_user)],
)
async def get_aeronave(
    matricula: str, session: Session, active_org: ActiveOrg
):
    db_aeronave = await session.scalar(
        select(Aeronave).where(
            Aeronave.matricula == matricula,
            Aeronave.projeto.in_(_projetos_da_org(active_org)),
        )
    )

    if not db_aeronave:
        raise HTTPException(
            status_code=HTTPStatus.NOT_FOUND,
            detail='Aeronave não encontrada',
        )

    return success_response(
        data=AeronavePublic.model_validate(db_aeronave),
    )


@router.put(
    '/{matricula}',
    summary='Atualizar aeronave',
    status_code=HTTPStatus.OK,
    response_model=ApiResponse[AeronavePublic],
)
async def update_aeronave(
    matricula: str,
    aeronave: AeronaveUpdate,
    session: Session,
    active_org: ActiveOrg,
    _: Annotated[User, Depends(permission_checker('ops.aeronaves', 'update'))],
):
    db_aeronave = await session.scalar(
        select(Aeronave).where(
            Aeronave.matricula == matricula,
            Aeronave.projeto.in_(_projetos_da_org(active_org)),
        )
    )

    if not db_aeronave:
        raise HTTPException(
            status_code=HTTPStatus.NOT_FOUND,
            detail='Aeronave não encontrada',
        )

    # `is_sim` é do projeto: aceito no corpo (client publicado ainda o
    # envia) e ignorado.
    dados = aeronave.model_dump(exclude_unset=True, exclude={'is_sim'})

    for key, value in dados.items():
        setattr(db_aeronave, key, value)

    await session.commit()
    await session.refresh(db_aeronave)

    return success_response(
        data=AeronavePublic.model_validate(db_aeronave),
        message='Aeronave atualizada com sucesso',
    )
