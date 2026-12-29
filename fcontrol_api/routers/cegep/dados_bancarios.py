from datetime import date
from decimal import Decimal
from http import HTTPStatus
from typing import Annotated, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import delete, func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.future import select

from fcontrol_api.database import get_session
from fcontrol_api.models.cegep.dados_bancarios import DadosBancarios
from fcontrol_api.models.shared.posto_grad import PostoGrad
from fcontrol_api.models.shared.users import User
from fcontrol_api.schemas.cegep.dados_bancarios import (
    DadosBancariosBulkDelete,
    DadosBancariosBulkDeleteResponse,
    DadosBancariosCreate,
    DadosBancariosPublic,
    DadosBancariosUpdate,
    DadosBancariosWithUser,
    RemuneracaoMilitar,
)
from fcontrol_api.schemas.response import ApiResponse
from fcontrol_api.security import (
    ActiveOrg,
    ensure_org_permission_or_owner,
    get_current_user,
    permission_checker,
)
from fcontrol_api.services.portal_transparencia import buscar_remuneracao
from fcontrol_api.utils.responses import success_response
from fcontrol_api.utils.strings import escape_like

Session = Annotated[AsyncSession, Depends(get_session)]
CurrentUser = Annotated[User, Depends(get_current_user)]

router = APIRouter(prefix='/dados-bancarios', tags=['CEGEP'])

# Dados bancários são PII financeira: leitura (inclusive consulta ao Portal
# da Transparência) e escrita restritas ao recurso `dados_bancarios`.
ViewBanco = Depends(permission_checker('cegep.dados_bancarios', 'view'))
CreateBanco = Depends(permission_checker('cegep.dados_bancarios', 'create'))
UpdateBanco = Depends(permission_checker('cegep.dados_bancarios', 'update'))
DeleteBanco = Depends(permission_checker('cegep.dados_bancarios', 'delete'))


class SyncRemuneracaoRequest(BaseModel):
    user_id: int = Field(description='ID do militar a consultar')
    mes_ano: date = Field(
        description='Mes de referencia (qualquer dia do mes alvo)'
    )


class SyncRemuneracaoResponse(BaseModel):
    cpf: str
    mes_ano: date
    remuneracao_bruta: Optional[Decimal] = None
    remuneracao_liquida: Optional[Decimal] = None


@router.get(
    '/',
    summary='Listar dados bancários de militares ativos',
    response_model=ApiResponse[list[DadosBancariosWithUser]],
    dependencies=[ViewBanco],
)
async def get_dados_bancarios(
    session: Session,
    active_org: ActiveOrg,
    user_id: int = None,
    search: str = None,
):
    """Lista dados bancários de usuários ativos (filtra por usuário/busca)"""
    query = (
        select(DadosBancarios)
        .join(User)
        .where(User.active.is_(True), User.unidade == active_org)
    )

    if user_id:
        query = query.where(DadosBancarios.user_id == user_id)

    if search:
        # Escapa %, _ e \ para a busca ser literal, não curinga
        termo = func.unaccent(f'%{escape_like(search)}%')
        query = query.where(
            func.unaccent(User.nome_guerra).ilike(termo, escape='\\')
            | func.unaccent(User.nome_completo).ilike(termo, escape='\\')
        )

    query = query.order_by(DadosBancarios.id)

    result = await session.execute(query)
    dados = result.scalars().all()

    return success_response(data=list(dados))


@router.get(
    '/orfaos',
    summary='Listar dados bancários de militares inativos',
    response_model=ApiResponse[list[DadosBancariosWithUser]],
    dependencies=[ViewBanco],
)
async def get_dados_bancarios_orfaos(
    session: Session,
    active_org: ActiveOrg,
):
    """Lista dados bancários cujo usuário está desativado (órfãos)"""
    query = (
        select(DadosBancarios)
        .join(User)
        .join(PostoGrad, PostoGrad.short == User.p_g)
        .where(User.active.is_(False), User.unidade == active_org)
        .order_by(
            PostoGrad.ant.asc(),
            User.ult_promo.asc().nulls_first(),
            func.coalesce(User.ant_rel, 0).asc(),
            User.id,
        )
    )

    result = await session.execute(query)
    dados = result.scalars().all()

    return success_response(data=list(dados))


@router.delete(
    '/orfaos',
    summary='Excluir dados bancários de militares inativos',
    response_model=ApiResponse[DadosBancariosBulkDeleteResponse],
    dependencies=[DeleteBanco],
)
async def delete_dados_bancarios_orfaos(
    session: Session,
    active_org: ActiveOrg,
    payload: DadosBancariosBulkDelete,
):
    """Remove dados bancários órfãos selecionados.

    Por segurança, deleta apenas a interseção entre os ids recebidos e
    os registros realmente órfãos (usuário desativado), recomputando o
    conjunto órfão dentro do handler. Nunca remove dados de usuário ativo.
    """
    ids_query = (
        select(DadosBancarios.id)
        .join(User)
        .where(
            DadosBancarios.id.in_(payload.ids),
            User.active.is_(False),
            User.unidade == active_org,
        )
    )

    result = await session.execute(ids_query)
    orfaos_ids = result.scalars().all()

    if orfaos_ids:
        await session.execute(
            delete(DadosBancarios).where(DadosBancarios.id.in_(orfaos_ids))
        )
        await session.commit()

    deleted = len(orfaos_ids)

    return success_response(
        data=DadosBancariosBulkDeleteResponse(deleted=deleted),
        message=f'{deleted} registros removidos com sucesso',
    )


@router.get(
    '/{dados_id}',
    summary='Obter dados bancários pelo ID do registro',
    response_model=ApiResponse[DadosBancariosWithUser],
    dependencies=[ViewBanco],
)
async def get_dados_bancarios_by_id(
    dados_id: int,
    session: Session,
    active_org: ActiveOrg,
):
    """Busca dados bancários por ID"""
    dados = await session.scalar(
        select(DadosBancarios)
        .join(User)
        .where(DadosBancarios.id == dados_id, User.unidade == active_org)
    )

    if not dados:
        raise HTTPException(
            status_code=HTTPStatus.NOT_FOUND,
            detail='Dados bancários não encontrados',
        )

    return success_response(data=dados)


@router.get(
    '/user/{user_id}',
    summary='Obter dados bancários de um militar',
    response_model=ApiResponse[DadosBancariosPublic],
)
async def get_dados_bancarios_by_user(
    user_id: int,
    session: Session,
    active_org: ActiveOrg,
    user: CurrentUser,
):
    """Busca dados bancários por ID do usuário.

    O próprio militar vê os seus dados (self-service do FatBird) sem a
    permissão; terceiros exigem 'cegep.dados_bancarios.view' na org ativa. Gate
    no handler (não como dependência) para permitir o dono.
    """
    await ensure_org_permission_or_owner(
        user, session, active_org, 'cegep.dados_bancarios', 'view', user_id
    )

    dados = await session.scalar(
        select(DadosBancarios)
        .join(User)
        .where(
            DadosBancarios.user_id == user_id,
            User.unidade == active_org,
        )
    )

    if not dados:
        raise HTTPException(
            status_code=HTTPStatus.NOT_FOUND,
            detail='Dados bancários não encontrados para este usuário',
        )

    return success_response(data=dados)


@router.get(
    '/user/{user_id}/remuneracao',
    summary='Obter remuneração de um militar',
    response_model=ApiResponse[RemuneracaoMilitar],
)
async def get_remuneracao_by_user(
    user_id: int,
    session: Session,
    active_org: ActiveOrg,
    user: CurrentUser,
):
    """Remuneração do militar, sem os dados bancários em volta.

    Base de cálculo da ajuda de custo nas propostas de comissionamento.
    Devolve só o valor e o mês de referência: quem planeja precisa do
    número, não de banco/agência/conta — o endpoint irmão
    `/user/{user_id}` continua para a tela de cadastro.

    Sem cadastro, `remuneracao` vem nula com 200 (e não 404): para quem
    planeja, militar sem remuneração cadastrada é caso normal, resolvido
    digitando o valor. Mesmo gate do irmão — remuneração é PII.
    """
    await ensure_org_permission_or_owner(
        user, session, active_org, 'cegep.dados_bancarios', 'view', user_id
    )

    # Projeção de duas colunas, não a entidade: `select(DadosBancarios)`
    # traria banco/agência/conta e ainda dispararia o segundo SELECT do
    # `lazy='selectin'` do relacionamento com User — o oposto da razão de
    # existir deste endpoint.
    row = (
        await session.execute(
            select(DadosBancarios.remuneracao, DadosBancarios.mes_ano)
            .join(User, User.id == DadosBancarios.user_id)
            .where(
                DadosBancarios.user_id == user_id,
                User.unidade == active_org,
            )
        )
    ).first()

    return success_response(
        data=RemuneracaoMilitar(
            user_id=user_id,
            remuneracao=row.remuneracao if row else None,
            mes_ano=row.mes_ano if row else None,
        )
    )


@router.post(
    '/sync-remuneracao',
    summary='Consultar remuneração no Portal da Transparência',
    response_model=ApiResponse[SyncRemuneracaoResponse],
    dependencies=[ViewBanco],
)
async def sync_remuneracao_portal(
    session: Session,
    active_org: ActiveOrg,
    payload: SyncRemuneracaoRequest,
):
    """Consulta o Portal da Transparencia para um usuario+mes.

    Funciona em modo create (sem registro ainda) e edit. NAO persiste
    no banco — o frontend decide se preenche o formulario e salva.
    """
    user = await session.scalar(
        select(User).where(
            User.id == payload.user_id, User.unidade == active_org
        )
    )
    if not user:
        raise HTTPException(
            status_code=HTTPStatus.NOT_FOUND,
            detail='Usuário não encontrado',
        )
    if not user.cpf:
        raise HTTPException(
            status_code=HTTPStatus.UNPROCESSABLE_ENTITY,
            detail='Usuário sem CPF cadastrado',
        )

    resultado = await buscar_remuneracao(user.cpf, payload.mes_ano)

    return success_response(
        data=SyncRemuneracaoResponse(
            cpf=user.cpf,
            mes_ano=resultado['mes_ano'],
            remuneracao_bruta=resultado['remuneracao_bruta'],
            remuneracao_liquida=resultado['remuneracao_liquida'],
        ),
        message='Remuneração consultada com sucesso',
    )


@router.post(
    '/',
    summary='Criar dados bancários de um militar',
    status_code=HTTPStatus.CREATED,
    response_model=ApiResponse[DadosBancariosPublic],
    dependencies=[CreateBanco],
)
async def create_dados_bancarios(
    session: Session,
    active_org: ActiveOrg,
    dados: DadosBancariosCreate,
):
    """Cria novos dados bancários para um usuário"""
    # Verifica se o usuário existe e está ativo na org ativa (escopo por
    # unidade); inativo nasceria como registro órfão
    user = await session.scalar(
        select(User).where(
            User.id == dados.user_id,
            User.unidade == active_org,
            User.active.is_(True),
        )
    )
    if not user:
        raise HTTPException(
            status_code=HTTPStatus.NOT_FOUND,
            detail='Usuário não encontrado ou inativo',
        )

    # Verifica se já existem dados bancários para este usuário
    dados_existentes = await session.scalar(
        select(DadosBancarios).where(DadosBancarios.user_id == dados.user_id)
    )
    if dados_existentes:
        raise HTTPException(
            status_code=HTTPStatus.BAD_REQUEST,
            detail='Já existem dados bancários cadastrados para este usuário',
        )

    dados_dict = dados.model_dump()
    new_dados = DadosBancarios(**dados_dict)

    session.add(new_dados)
    try:
        await session.commit()
    except IntegrityError:
        # Corrida: outro POST gravou entre a checagem e o commit (unique)
        await session.rollback()
        raise HTTPException(
            status_code=HTTPStatus.BAD_REQUEST,
            detail='Já existem dados bancários cadastrados para este usuário',
        )
    await session.refresh(new_dados)

    return success_response(
        data=DadosBancariosPublic.model_validate(new_dados),
        message='Dados bancários criados com sucesso',
    )


@router.put(
    '/{dados_id}',
    summary='Atualizar dados bancários',
    response_model=ApiResponse[None],
    dependencies=[UpdateBanco],
)
async def update_dados_bancarios(
    dados_id: int,
    session: Session,
    active_org: ActiveOrg,
    dados: DadosBancariosUpdate,
):
    """Atualiza dados bancários existentes"""
    db_dados = await session.scalar(
        select(DadosBancarios)
        .join(User)
        .where(DadosBancarios.id == dados_id, User.unidade == active_org)
    )

    if not db_dados:
        raise HTTPException(
            status_code=HTTPStatus.NOT_FOUND,
            detail='Dados bancários não encontrados',
        )

    for key, value in dados.model_dump(exclude_unset=True).items():
        setattr(db_dados, key, value)

    await session.commit()
    await session.refresh(db_dados)

    return success_response(message='Dados bancários atualizados com sucesso')


@router.delete(
    '/{dados_id}',
    summary='Excluir dados bancários',
    response_model=ApiResponse[None],
    dependencies=[DeleteBanco],
)
async def delete_dados_bancarios(
    dados_id: int,
    session: Session,
    active_org: ActiveOrg,
):
    """Deleta dados bancários"""
    db_dados = await session.scalar(
        select(DadosBancarios)
        .join(User)
        .where(DadosBancarios.id == dados_id, User.unidade == active_org)
    )

    if not db_dados:
        raise HTTPException(
            status_code=HTTPStatus.NOT_FOUND,
            detail='Dados bancários não encontrados',
        )

    await session.delete(db_dados)
    await session.commit()

    return success_response(message='Dados bancários deletados com sucesso')
