from http import HTTPStatus
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from fcontrol_api.database import get_session
from fcontrol_api.models.instrucao.cartoes import Cartao
from fcontrol_api.models.shared.posto_grad import PostoGrad
from fcontrol_api.models.shared.tripulantes import Tripulante
from fcontrol_api.models.shared.users import User
from fcontrol_api.schemas.instrucao.cartoes import (
    CartaoOrfaoPublic,
    CartoesOrfaosDelete,
    CartoesOrfaosDeleteResponse,
    CartoesOrfaosResumo,
    CartoesPublic,
    CartoesUpdate,
    TripCartoesOut,
)
from fcontrol_api.schemas.response import ApiResponse
from fcontrol_api.security import (
    ActiveOrg,
    ensure_org_permission_or_owner,
    get_current_user,
    permission_checker,
)
from fcontrol_api.utils.responses import success_response

Session = Annotated[AsyncSession, Depends(get_session)]
CurrentUser = Annotated[User, Depends(get_current_user)]

router = APIRouter(prefix='/cartoes', tags=['Instrucao'])

# Cartão de instrução (idiomas/CVI) é qualificação do piloto: leitura
# exige 'view' e cada escrita a sua ação. Admin da org ativa tem bypass.
ViewCartao = Depends(permission_checker('instrucao.cartoes', 'view'))
DeleteCartao = Depends(permission_checker('instrucao.cartoes', 'delete'))


@router.get(
    '/',
    summary='Listar pilotos com cartões de instrução (idiomas e CVI)',
    response_model=ApiResponse[list[TripCartoesOut]],
    dependencies=[ViewCartao],
)
async def list_cartoes(
    session: Session,
    active_org: ActiveOrg,
):
    """Lista pilotos ativos da org ativa com seus cartoes (idiomas/CVI)."""
    pilot_filter = Tripulante.func == 'pil'

    query = (
        select(
            Tripulante.id.label('trip_id'),
            User.id.label('user_id'),
            User.p_g,
            User.nome_guerra,
            User.nome_completo,
            User.saram,
            Cartao.id.label('cartao_id'),
            Cartao.ptai_validade,
            Cartao.tai_s_validade,
            Cartao.tai_s1_validade,
            Cartao.cvi_validade,
            Cartao.hab_espanhol,
            Cartao.val_espanhol,
            Cartao.hab_ingles,
            Cartao.val_ingles,
        )
        .select_from(Tripulante)
        .join(User, User.id == Tripulante.user_id)
        .join(PostoGrad, PostoGrad.short == User.p_g)
        .outerjoin(
            Cartao,
            Cartao.user_id == User.id,
        )
        .where(
            Tripulante.active.is_(True),
            Tripulante.uae == active_org,
            User.active.is_(True),
        )
        .where(pilot_filter)
        .order_by(
            PostoGrad.ant.asc(),
            User.ult_promo.asc().nulls_first(),
            func.coalesce(User.ant_rel, 0).asc(),
            User.id,
        )
    )

    rows = await session.execute(query)
    items = [
        TripCartoesOut(
            trip_id=r.trip_id,
            user_id=r.user_id,
            p_g=r.p_g,
            nome_guerra=r.nome_guerra,
            nome_completo=r.nome_completo,
            saram=r.saram,
            cartao=CartoesPublic(
                id=r.cartao_id,
                user_id=r.user_id,
                ptai_validade=r.ptai_validade,
                tai_s_validade=r.tai_s_validade,
                tai_s1_validade=r.tai_s1_validade,
                cvi_validade=r.cvi_validade,
                hab_espanhol=r.hab_espanhol,
                val_espanhol=r.val_espanhol,
                hab_ingles=r.hab_ingles,
                val_ingles=r.val_ingles,
            )
            if r.cartao_id is not None
            else None,
        )
        for r in rows.all()
    ]

    return success_response(data=items)


@router.get(
    '/orfaos',
    summary='Listar cartões de instrução de militares inativos',
    response_model=ApiResponse[CartoesOrfaosResumo],
    dependencies=[ViewCartao],
)
async def get_cartoes_orfaos(session: Session, active_org: ActiveOrg):
    """Cartoes de instrucao de militares inativos da org (limpeza)."""
    result = await session.execute(
        select(User)
        .join(Cartao, Cartao.user_id == User.id)
        .join(PostoGrad, PostoGrad.short == User.p_g)
        .where(
            User.active.is_(False),
            User.unidade == active_org,
        )
        .order_by(
            PostoGrad.ant.asc(),
            User.ult_promo.asc().nulls_first(),
            func.coalesce(User.ant_rel, 0).asc(),
            User.id,
        )
    )

    itens = [
        CartaoOrfaoPublic(
            user_id=militar.id,
            p_g=militar.p_g,
            nome_guerra=militar.nome_guerra,
            nome_completo=militar.nome_completo,
        )
        for militar in result.scalars().all()
    ]

    return success_response(
        data=CartoesOrfaosResumo(total_registros=len(itens), itens=itens),
    )


@router.delete(
    '/orfaos',
    summary='Excluir cartões de instrução de militares inativos',
    response_model=ApiResponse[CartoesOrfaosDeleteResponse],
    dependencies=[DeleteCartao],
)
async def delete_cartoes_orfaos(
    payload: CartoesOrfaosDelete,
    session: Session,
    active_org: ActiveOrg,
):
    """Remove os cartoes de instrucao dos militares inativos selecionados."""
    users_validos = select(User.id).where(
        User.id.in_(payload.user_ids),
        User.active.is_(False),
        User.unidade == active_org,
    )

    cartoes = (
        await session.scalars(
            select(Cartao).where(Cartao.user_id.in_(users_validos))
        )
    ).all()

    for cartao in cartoes:
        await session.delete(cartao)

    await session.commit()

    return success_response(
        data=CartoesOrfaosDeleteResponse(deleted=len(cartoes)),
        message=f'{len(cartoes)} cartao(oes) de instrucao removido(s)',
    )


@router.put(
    '/{trip_id}',
    summary='Criar ou atualizar cartão de instrução de um tripulante',
    response_model=ApiResponse[None],
)
async def upsert_cartao(
    trip_id: int,
    session: Session,
    active_org: ActiveOrg,
    user: CurrentUser,
    dados: CartoesUpdate,
):
    """Cria ou atualiza o cartao (idiomas e CVI) de um tripulante."""
    tripulante = await session.scalar(
        select(Tripulante).where(
            Tripulante.id == trip_id,
            Tripulante.active.is_(True),
            Tripulante.uae == active_org,
        )
    )
    if not tripulante:
        raise HTTPException(
            status_code=HTTPStatus.NOT_FOUND,
            detail='Tripulante não encontrado',
        )

    cartao = await session.scalar(
        select(Cartao).where(Cartao.user_id == tripulante.user_id)
    )

    # Upsert exige a ação correspondente: 'update' se já existe, senão
    # 'create'. owner_id=None → cai direto na checagem de permissão.
    await ensure_org_permission_or_owner(
        user,
        session,
        active_org,
        'instrucao.cartoes',
        'update' if cartao else 'create',
        owner_id=None,
    )

    if cartao:
        for key, value in dados.model_dump(exclude_unset=True).items():
            setattr(cartao, key, value)
        message = 'Cartao atualizado com sucesso'
    else:
        cartao = Cartao(
            user_id=tripulante.user_id,
            ptai_validade=dados.ptai_validade,
            tai_s_validade=dados.tai_s_validade,
            tai_s1_validade=dados.tai_s1_validade,
            cvi_validade=dados.cvi_validade,
            hab_espanhol=dados.hab_espanhol,
            val_espanhol=dados.val_espanhol,
            hab_ingles=dados.hab_ingles,
            val_ingles=dados.val_ingles,
        )
        session.add(cartao)
        message = 'Cartao cadastrado com sucesso'

    await session.commit()

    return success_response(message=message)


@router.delete(
    '/{trip_id}',
    summary='Excluir cartão de instrução de um tripulante',
    response_model=ApiResponse[None],
    dependencies=[DeleteCartao],
)
async def delete_cartao(
    trip_id: int,
    session: Session,
    active_org: ActiveOrg,
):
    """Remove o cartao (idiomas e CVI) de um tripulante."""
    tripulante = await session.scalar(
        select(Tripulante).where(
            Tripulante.id == trip_id,
            Tripulante.active.is_(True),
            Tripulante.uae == active_org,
        )
    )
    if not tripulante:
        raise HTTPException(
            status_code=HTTPStatus.NOT_FOUND,
            detail='Tripulante não encontrado',
        )

    cartao = await session.scalar(
        select(Cartao).where(Cartao.user_id == tripulante.user_id)
    )
    if not cartao:
        raise HTTPException(
            status_code=HTTPStatus.NOT_FOUND,
            detail='Cartão não encontrado',
        )

    await session.delete(cartao)
    await session.commit()

    return success_response(message='Cartão removido com sucesso')
