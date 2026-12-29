import asyncio
import logging
from datetime import date
from http import HTTPStatus
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import and_, delete, exists, func, or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.future import select

from fcontrol_api.database import get_session
from fcontrol_api.models.aeromedica.atas import AtaInspecao
from fcontrol_api.models.aeromedica.cartoes import CartaoSaude
from fcontrol_api.models.security.logs import UserActionLog
from fcontrol_api.models.shared.posto_grad import PostoGrad
from fcontrol_api.models.shared.tripulantes import Tripulante
from fcontrol_api.models.shared.users import User
from fcontrol_api.schemas.aeromedica.cartoes import (
    CartaoSaudeCreate,
    CartaoSaudePublic,
    CartaoSaudeUpdate,
    CartaoSaudeWithUser,
    OrfaoAeromedicaPublic,
    OrfaosAeromedicaDelete,
    OrfaosAeromedicaDeleteResponse,
    OrfaosAeromedicaResumo,
    UserCartaoSaude,
)
from fcontrol_api.schemas.logs import UserActionLogOut
from fcontrol_api.schemas.response import ApiResponse
from fcontrol_api.security import (
    ActiveOrg,
    ensure_org_permission_or_owner,
    get_current_user,
    permission_checker,
)
from fcontrol_api.services.logs import log_user_action
from fcontrol_api.services.storage import delete_file
from fcontrol_api.utils.responses import success_response

logger = logging.getLogger(__name__)

Session = Annotated[AsyncSession, Depends(get_session)]
CurrentUser = Annotated[User, Depends(get_current_user)]

router = APIRouter(prefix='/cartoes-saude', tags=['Aeromedica'])

# Bucket do domínio aeromédica (mesma constante do router de atas) — a
# limpeza de órfãos remove os PDFs das atas junto com os registros.
BUCKET = 'aeromedica'

# Namespace do log de auditoria — espelha o recurso RBAC do domínio. As atas
# gravam sob o MESMO namespace (compartilham o gate e a linha do tempo do
# militar): anexar uma ata mexe no CEMAL do cartão, e em trilhas separadas
# essa alteração apareceria sem causa.
#
# `resource_id` é o **user_id**, nunca o id do cartão: o cartão é 1:1 com o
# militar e seu id não sobrevive a um delete+recadastro — a linha do tempo
# ficaria partida em duas.
LOG_RESOURCE = 'aeromedica.cartoes'

# Dados de saúde são sensíveis: toda leitura exige 'view' e cada escrita a
# sua ação. Admin da org ativa tem bypass (ver permission_checker).
ViewCartao = Depends(permission_checker('aeromedica.cartoes', 'view'))
CreateCartao = Depends(permission_checker('aeromedica.cartoes', 'create'))
UpdateCartao = Depends(permission_checker('aeromedica.cartoes', 'update'))
DeleteCartao = Depends(permission_checker('aeromedica.cartoes', 'delete'))


@router.get(
    '/',
    summary='Listar militares com seus cartões de saúde',
    response_model=ApiResponse[list[UserCartaoSaude]],
    dependencies=[ViewCartao],
)
async def get_cartoes_saude(
    session: Session,
    active_org: ActiveOrg,
    search: str | None = None,
    p_g: str | None = None,
    funcao: str | None = None,
    tripulante: bool | None = None,
):
    """Lista usuarios com seus cartoes de saude."""
    cemal_tem_ata = (
        exists(
            select(AtaInspecao.id).where(
                AtaInspecao.user_id == User.id,
                AtaInspecao.validade_inspsau == CartaoSaude.cemal,
            )
        )
        .correlate(User, CartaoSaude)
        .label('cemal_tem_ata')
    )

    total_atas = (
        select(func.count(AtaInspecao.id))
        .where(AtaInspecao.user_id == User.id)
        .correlate(User)
        .scalar_subquery()
        .label('total_atas')
    )

    query = (
        select(
            User,
            CartaoSaude,
            Tripulante.id,
            cemal_tem_ata,
            total_atas,
        )
        .join(PostoGrad)
        .outerjoin(
            Tripulante,
            and_(
                Tripulante.user_id == User.id,
                Tripulante.active.is_(True),
                Tripulante.uae == active_org,
            ),
        )
        .outerjoin(
            CartaoSaude,
            CartaoSaude.user_id == User.id,
        )
        .where(
            User.active.is_(True),
            User.unidade == active_org,
        )
    )

    # Escopo por org via User.unidade; o param filtra apenas se o usuario
    # tem vinculo de tripulante ativo.
    if tripulante is True:
        query = query.where(Tripulante.id.isnot(None))
    elif tripulante is False:
        query = query.where(Tripulante.id.is_(None))

    if search:
        safe = (
            search
            .replace('\\', '\\\\')
            .replace('%', '\\%')
            .replace('_', '\\_')
        )
        pattern = f'%{safe}%'
        query = query.where(
            func.unaccent(User.nome_guerra).ilike(func.unaccent(pattern))
            | func.unaccent(User.nome_completo).ilike(func.unaccent(pattern))
        )

    if p_g:
        pgs = [p.strip() for p in p_g.split(',')]
        query = query.where(User.p_g.in_(pgs))

    if funcao:
        funcs = [f.strip() for f in funcao.split(',')]
        query = query.where(Tripulante.func.in_(funcs))

    query = query.order_by(
        PostoGrad.ant.asc(),
        User.ult_promo.asc().nulls_first(),
        func.coalesce(User.ant_rel, 0).asc(),
        User.id,
    )

    result = await session.execute(query)
    rows = result.unique().all()

    data = [
        UserCartaoSaude(
            user=row[0],
            cartao=row[1],
            tripulante=row[2] is not None,
            cemal_tem_ata=row[3] if row[1] and row[1].cemal else None,
            total_atas=row[4],
        )
        for row in rows
    ]

    return success_response(data=data)


@router.get(
    '/orfaos',
    summary='Listar cartões de saúde e atas de militares inativos',
    response_model=ApiResponse[OrfaosAeromedicaResumo],
    dependencies=[DeleteCartao],
)
async def get_orfaos_aeromedica(session: Session, active_org: ActiveOrg):
    """Documentos aeromédicos de militares inativos da org (limpeza).

    Agrupa por militar: cartão de saúde e/ou atas de inspeção. A exclusão
    (DELETE /orfaos) é conjunta — apaga cartão e atas do militar de uma vez.
    """
    result = await session.execute(
        select(
            User.id,
            User.p_g,
            User.nome_guerra,
            User.nome_completo,
            CartaoSaude.id.label('cartao_id'),
            func.count(AtaInspecao.id).label('total_atas'),
            func.coalesce(func.sum(AtaInspecao.file_size), 0).label(
                'atas_size'
            ),
        )
        .join(PostoGrad, PostoGrad.short == User.p_g)
        .outerjoin(CartaoSaude, CartaoSaude.user_id == User.id)
        .outerjoin(AtaInspecao, AtaInspecao.user_id == User.id)
        .where(
            User.active.is_(False),
            User.unidade == active_org,
        )
        .group_by(
            User.id,
            User.p_g,
            User.nome_guerra,
            User.nome_completo,
            CartaoSaude.id,
            PostoGrad.ant,
        )
        .having(
            or_(
                CartaoSaude.id.is_not(None),
                func.count(AtaInspecao.id) > 0,
            )
        )
        .order_by(
            PostoGrad.ant.asc(),
            User.ult_promo.asc().nulls_first(),
            func.coalesce(User.ant_rel, 0).asc(),
            User.id,
        )
    )

    itens = []
    total_cartoes = 0
    total_atas = 0
    atas_size = 0
    for row in result.all():
        total_cartoes += int(row.cartao_id is not None)
        total_atas += row.total_atas
        atas_size += row.atas_size
        itens.append(
            OrfaoAeromedicaPublic(
                user_id=row.id,
                p_g=row.p_g,
                nome_guerra=row.nome_guerra,
                nome_completo=row.nome_completo,
                tem_cartao=row.cartao_id is not None,
                total_atas=row.total_atas,
                atas_size=row.atas_size,
            )
        )

    return success_response(
        data=OrfaosAeromedicaResumo(
            total_militares=len(itens),
            total_cartoes=total_cartoes,
            total_atas=total_atas,
            atas_size=atas_size,
            itens=itens,
        ),
    )


@router.delete(
    '/orfaos',
    summary='Excluir cartões de saúde e atas de militares inativos',
    response_model=ApiResponse[OrfaosAeromedicaDeleteResponse],
    dependencies=[DeleteCartao],
)
async def delete_orfaos_aeromedica(
    payload: OrfaosAeromedicaDelete,
    session: Session,
    active_org: ActiveOrg,
):
    """Remove cartão E atas dos militares inativos selecionados."""
    users_validos = select(User.id).where(
        User.id.in_(payload.user_ids),
        User.active.is_(False),
        User.unidade == active_org,
    )

    atas = (
        await session.scalars(
            select(AtaInspecao).where(AtaInspecao.user_id.in_(users_validos))
        )
    ).all()
    for ata in atas:
        # Tolera falha ao remover o PDF (ex.: já ausente no storage) para
        # garantir consistência banco↔storage: o registro sai do banco
        # mesmo que o objeto físico não exista mais.
        try:
            await asyncio.to_thread(delete_file, BUCKET, ata.file_path)
        except Exception:
            logger.warning(
                'Falha ao remover arquivo da ata órfã %s (%s)',
                ata.id,
                ata.file_path,
                exc_info=True,
            )
        await session.delete(ata)

    cartoes = (
        await session.scalars(
            select(CartaoSaude).where(CartaoSaude.user_id.in_(users_validos))
        )
    ).all()
    for cartao in cartoes:
        await session.delete(cartao)

    # A trilha de auditoria destes militares sai junto com os documentos —
    # inclusive o evento desta limpeza. O `before`/`after` guarda as datas de
    # inspeção e o nome dos PDFs: mantê-lo deixaria o dado de saúde no banco
    # justamente depois de o documento ter sido apagado, que é o oposto do
    # propósito desta tela. Mesmo tratamento que comiss e old_unavailability
    # dão às suas trilhas ao remover o recurso.
    await session.execute(
        delete(UserActionLog).where(
            UserActionLog.resource == LOG_RESOURCE,
            UserActionLog.resource_id.in_(users_validos),
        )
    )

    await session.commit()

    return success_response(
        data=OrfaosAeromedicaDeleteResponse(
            cartoes=len(cartoes),
            atas=len(atas),
        ),
        message=(
            f'{len(cartoes)} cartão(ões) e {len(atas)} ata(s) removido(s)'
        ),
    )


@router.get(
    '/{cartao_id}',
    summary='Obter cartão de saúde pelo ID do cartão',
    response_model=ApiResponse[CartaoSaudeWithUser],
    dependencies=[ViewCartao],
)
async def get_cartao_saude_by_id(
    cartao_id: int,
    session: Session,
):
    """Busca cartao de saude por ID"""
    cartao = await session.scalar(
        select(CartaoSaude).where(CartaoSaude.id == cartao_id)
    )

    if not cartao:
        raise HTTPException(
            status_code=HTTPStatus.NOT_FOUND,
            detail='Cartão de saúde não encontrado',
        )

    return success_response(data=cartao)


@router.get(
    '/user/{user_id}',
    summary='Obter cartão de saúde de um militar',
    response_model=ApiResponse[CartaoSaudePublic | None],
)
async def get_cartao_saude_by_user(
    user_id: int,
    session: Session,
    user: CurrentUser,
    active_org: ActiveOrg,
):
    """Busca cartao de saude por ID do usuario.

    O próprio militar vê o seu cartão (self-service do FatBird) sem a
    permissão; terceiros exigem 'aeromedica.cartoes.view' no vínculo da org
    ativa. Gate no handler (não como dependência) para permitir o owner.

    O gate autoriza a AÇÃO, não o ALVO: quem tem a permissão na sua unidade
    a teria sobre qualquer `user_id`. O escopo do alvo é a query — só cartões
    de militares da org ativa (`User.unidade`), como no resto do módulo.
    """
    await ensure_org_permission_or_owner(
        user, session, active_org, 'aeromedica.cartoes', 'view', user_id
    )

    cartao = await session.scalar(
        select(CartaoSaude)
        .join(User, User.id == CartaoSaude.user_id)
        .where(
            CartaoSaude.user_id == user_id,
            User.unidade == active_org,
        )
    )

    return success_response(data=cartao)


@router.get(
    '/user/{user_id}/historico',
    summary='Listar alterações do cartão de saúde e atas de um militar',
    response_model=ApiResponse[list[UserActionLogOut]],
    dependencies=[ViewCartao],
)
async def get_historico_cartao_saude(
    user_id: int,
    session: Session,
    active_org: ActiveOrg,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
):
    """Trilha de auditoria do cartão de saúde e das atas de um militar.

    Endpoint do domínio, e não o genérico `/logs/user-actions`: `before` e
    `after` carregam data de inspeção de saúde, então a leitura tem que
    passar pelo mesmo gate do cartão ('aeromedica.cartoes.view') — o
    genérico atende qualquer token válido.

    O gate autoriza a AÇÃO, não o ALVO: o militar é escopado à org ativa
    (`User.unidade`), como no resto do módulo.
    """
    alvo = await session.scalar(
        select(User.id).where(
            User.id == user_id,
            User.unidade == active_org,
        )
    )
    if not alvo:
        raise HTTPException(
            status_code=HTTPStatus.NOT_FOUND,
            detail='Usuário não encontrado',
        )

    logs = await session.scalars(
        select(UserActionLog)
        .where(
            UserActionLog.resource == LOG_RESOURCE,
            UserActionLog.resource_id == user_id,
        )
        .order_by(
            UserActionLog.timestamp.desc(),
            UserActionLog.id.desc(),
        )
        .limit(limit)
    )

    return success_response(data=list(logs.all()))


@router.post(
    '/',
    summary='Criar cartão de saúde',
    status_code=HTTPStatus.CREATED,
    response_model=ApiResponse[CartaoSaudePublic],
    dependencies=[CreateCartao],
)
async def create_cartao_saude(
    session: Session,
    active_org: ActiveOrg,
    current_user: CurrentUser,
    dados: CartaoSaudeCreate,
):
    """Cria novo cartao de saude para um usuario"""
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
            detail='Usuário não encontrado',
        )

    cartao_existente = await session.scalar(
        select(CartaoSaude).where(CartaoSaude.user_id == dados.user_id)
    )
    if cartao_existente:
        raise HTTPException(
            status_code=HTTPStatus.BAD_REQUEST,
            detail=('Já existe cartão de saúde cadastrado para este usuário'),
        )

    dados_dict = dados.model_dump()
    new_cartao = CartaoSaude(**dados_dict)

    session.add(new_cartao)

    # Antes do commit de propósito: se o insert bater no unique de user_id, o
    # rollback leva o log junto e a trilha não ganha um evento que não houve.
    await log_user_action(
        session=session,
        user_id=current_user.id,
        action='create',
        resource=LOG_RESOURCE,
        resource_id=dados.user_id,
        after={
            'prontuario': dados.prontuario,
            'cemal': dados.cemal.isoformat() if dados.cemal else None,
            'tovn': dados.tovn.isoformat() if dados.tovn else None,
            'imae': dados.imae.isoformat() if dados.imae else None,
        },
    )

    # Fecha a janela entre o check acima e o insert: duas requisições
    # concorrentes passam pelo check, mas o unique de user_id garante que
    # só uma persiste — a outra vira 400 em vez de 500.
    try:
        await session.commit()
    except IntegrityError as exc:
        await session.rollback()
        raise HTTPException(
            status_code=HTTPStatus.BAD_REQUEST,
            detail='Já existe cartão de saúde cadastrado para este usuário',
        ) from exc
    await session.refresh(new_cartao)

    return success_response(
        data=CartaoSaudePublic.model_validate(new_cartao),
        message='Cartão de saúde criado com sucesso',
    )


@router.put(
    '/{cartao_id}',
    summary='Atualizar cartão de saúde',
    response_model=ApiResponse[None],
    dependencies=[UpdateCartao],
)
async def update_cartao_saude(
    cartao_id: int,
    session: Session,
    active_org: ActiveOrg,
    current_user: CurrentUser,
    dados: CartaoSaudeUpdate,
):
    """Atualiza cartao de saude existente"""
    db_cartao = await session.scalar(
        select(CartaoSaude)
        .join(User, User.id == CartaoSaude.user_id)
        .where(
            CartaoSaude.id == cartao_id,
            User.unidade == active_org,
            User.active.is_(True),
        )
    )

    if not db_cartao:
        raise HTTPException(
            status_code=HTTPStatus.NOT_FOUND,
            detail='Cartão de saúde não encontrado',
        )

    before_patch: dict = {}
    after_patch: dict = {}
    for key, value in dados.model_dump(exclude_unset=True).items():
        atual = getattr(db_cartao, key)
        if atual != value:
            before_patch[key] = (
                atual.isoformat() if isinstance(atual, date) else atual
            )
            after_patch[key] = (
                value.isoformat() if isinstance(value, date) else value
            )
        setattr(db_cartao, key, value)

    # PUT com payload idêntico ao persistido não é alteração: sem esta guarda
    # o histórico ganharia uma entrada de diff vazio a cada "Atualizar".
    if after_patch:
        await log_user_action(
            session=session,
            user_id=current_user.id,
            action='update',
            resource=LOG_RESOURCE,
            resource_id=db_cartao.user_id,
            before=before_patch,
            after=after_patch,
        )

    await session.commit()
    await session.refresh(db_cartao)

    return success_response(message='Cartão de saúde atualizado com sucesso')


@router.delete(
    '/{cartao_id}',
    summary='Excluir cartão de saúde',
    response_model=ApiResponse[None],
    dependencies=[DeleteCartao],
)
async def delete_cartao_saude(
    cartao_id: int,
    session: Session,
    active_org: ActiveOrg,
    current_user: CurrentUser,
):
    """Deleta cartao de saude"""
    db_cartao = await session.scalar(
        select(CartaoSaude)
        .join(User, User.id == CartaoSaude.user_id)
        .where(
            CartaoSaude.id == cartao_id,
            User.unidade == active_org,
            User.active.is_(True),
        )
    )

    if not db_cartao:
        raise HTTPException(
            status_code=HTTPStatus.NOT_FOUND,
            detail='Cartão de saúde não encontrado',
        )

    await log_user_action(
        session=session,
        user_id=current_user.id,
        action='delete',
        resource=LOG_RESOURCE,
        resource_id=db_cartao.user_id,
        before={
            'prontuario': db_cartao.prontuario,
            'cemal': db_cartao.cemal.isoformat() if db_cartao.cemal else None,
            'tovn': db_cartao.tovn.isoformat() if db_cartao.tovn else None,
            'imae': db_cartao.imae.isoformat() if db_cartao.imae else None,
        },
    )

    await session.delete(db_cartao)
    await session.commit()

    return success_response(message='Cartão de saúde deletado com sucesso')
