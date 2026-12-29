from datetime import date, datetime, time
from typing import Annotated

from fastapi import APIRouter, Depends, Query
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from fcontrol_api.database import get_session
from fcontrol_api.models.cegep.missoes import FragMis, UserFrag
from fcontrol_api.models.shared.users import User
from fcontrol_api.schemas.cegep.financeiro import PagamentoItem, UserFragPublic
from fcontrol_api.schemas.cegep.missoes import (
    FragMisEmbed,
    FragMisSchema,
    normalizar_n_doc,
)
from fcontrol_api.schemas.response import ApiPaginatedResponse
from fcontrol_api.security import (
    ActiveOrg,
    ensure_org_permission_or_owner,
    get_current_user,
)
from fcontrol_api.services.custos import AvaliacaoCusto, custo_missao
from fcontrol_api.services.custos.congelamento import missoes_congeladas
from fcontrol_api.services.missao import avaliar_missao
from fcontrol_api.utils.responses import paginated_response

Session = Annotated[AsyncSession, Depends(get_session)]
CurrentUser = Annotated[User, Depends(get_current_user)]

router = APIRouter(prefix='/financeiro', tags=['CEGEP'])


@router.get(
    '/pgts',
    summary='Listar pagamentos de missões por militar',
    response_model=ApiPaginatedResponse[PagamentoItem],
)
async def get_pgto(
    session: Session,
    active_org: ActiveOrg,
    current_user: CurrentUser,
    tipo_doc: list[str] = Query(None, description='Tipos de documento'),
    n_doc: str = None,
    sit: list[str] = Query(None, description='Situações'),
    user: str = None,
    user_id: int = None,
    tipo: list[str] = Query(None, description='Tipos de missão'),
    ini: date = None,
    fim: date = None,
    page: int = Query(1, ge=1, description='Número da página'),
    limit: int = Query(20, ge=1, le=1000, description='Itens por página'),
):
    # Leitura financeira de missões CEGEP. O próprio militar vê seus
    # pagamentos (user_id == ele) sem a permissão — usado pelo portal
    # FatBird. Qualquer consulta mais ampla exige 'cegep.missoes.view'.
    await ensure_org_permission_or_owner(
        current_user, session, active_org, 'cegep.missoes', 'view', user_id
    )

    # Query base com joins (missões da org ativa)
    base_query = (
        select(UserFrag, FragMis)
        .join(FragMis, (FragMis.id == UserFrag.frag_id))
        .join(User, (User.id == UserFrag.user_id))
        .where(FragMis.uae == active_org)
        .options(selectinload(FragMis.users))
    )

    # Query para contagem
    count_query = (
        select(func.count())
        .select_from(UserFrag)
        .join(FragMis, (FragMis.id == UserFrag.frag_id))
        .join(User, (User.id == UserFrag.user_id))
        .where(FragMis.uae == active_org)
    )

    # Aplicar filtros em ambas as queries
    if tipo_doc:
        base_query = base_query.where(FragMis.tipo_doc.in_(tipo_doc))
        count_query = count_query.where(FragMis.tipo_doc.in_(tipo_doc))

    if n_doc and n_doc.strip().isdigit():
        nd = normalizar_n_doc(n_doc)
        base_query = base_query.where(FragMis.n_doc == nd)
        count_query = count_query.where(FragMis.n_doc == nd)

    if sit:
        base_query = base_query.where(UserFrag.sit.in_(sit))
        count_query = count_query.where(UserFrag.sit.in_(sit))

    if user_id:
        base_query = base_query.where(UserFrag.user_id == user_id)
        count_query = count_query.where(UserFrag.user_id == user_id)

    if user:
        user_filter = func.unaccent(User.nome_guerra).ilike(
            func.unaccent(f'%{user}%')
        ) | func.unaccent(User.nome_completo).ilike(func.unaccent(f'%{user}%'))
        base_query = base_query.where(user_filter)
        count_query = count_query.where(user_filter)

    if tipo:
        base_query = base_query.where(FragMis.tipo.in_(tipo))
        count_query = count_query.where(FragMis.tipo.in_(tipo))

    if ini:
        ini = datetime.combine(ini, time(0, 0, 0))
        base_query = base_query.where(FragMis.afast >= ini)
        count_query = count_query.where(FragMis.afast >= ini)

    if fim:
        fim = datetime.combine(fim, time(23, 59, 59))
        base_query = base_query.where(FragMis.afast <= fim)
        count_query = count_query.where(FragMis.afast <= fim)

    # Executar contagem total
    total_result = await session.execute(count_query)
    total = total_result.scalar()

    # Aplicar ordenação e paginação
    # Ordenação determinística: afast > frag_id > user_frag_id
    # Garante consistência na paginação quando múltiplos usuários
    # estão na mesma missão (mesmo afast)
    offset = (page - 1) * limit
    stmt = (
        base_query
        .order_by(
            FragMis.afast.desc(),
            FragMis.id.desc(),
            UserFrag.id,
        )
        .offset(offset)
        .limit(limit)
    )

    result = await session.execute(stmt)
    result: list[tuple[UserFrag, FragMis]] = result.all()

    # Congelamento das missões da página numa query só; a avaliação do cache
    # é por missão (várias linhas da página podem ser da mesma missão).
    congeladas = await missoes_congeladas(
        list({missao.id for _, missao in result}), session
    )
    avaliacoes: dict[int, AvaliacaoCusto] = {}

    items = []
    for usr_frg, missao in result:
        if missao.id not in avaliacoes:
            avaliacoes[missao.id] = await avaliar_missao(
                missao, session, congelada=missao.id in congeladas
            )
        mis_dict = FragMisSchema.model_validate(missao).model_dump(
            exclude={'users'}
        )
        mis_dict = custo_missao(
            usr_frg.p_g, usr_frg.sit, mis_dict, avaliacoes[missao.id]
        )

        items.append(
            PagamentoItem(
                user_mis=UserFragPublic.model_validate(usr_frg),
                missao=FragMisEmbed.model_validate(mis_dict),
            )
        )

    return paginated_response(
        items=items,
        total=total,
        page=page,
        per_page=limit,
    )
