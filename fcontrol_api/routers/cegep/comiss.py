import json
from decimal import Decimal
from http import HTTPStatus
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import and_, delete, func
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.future import select
from sqlalchemy.orm import selectinload

from fcontrol_api.database import get_session
from fcontrol_api.models.cegep.comiss import Comissionamento
from fcontrol_api.models.cegep.missoes import FragMis, UserFrag
from fcontrol_api.models.cegep.orcamento import OrcamentoAnual
from fcontrol_api.models.security.logs import UserActionLog
from fcontrol_api.models.shared.users import User
from fcontrol_api.schemas.cegep.comiss import (
    ComissAberto,
    ComissAbertura,
    ComissDeletePreview,
    ComissDetail,
    ComissFechamento,
    ComissLogOut,
    ComissMissaoPreview,
    ComissOrderBy,
    ComissPublic,
    ComissReadSchema,
    ComissSchema,
    ComissSummaryResponse,
    ComissSummaryTotal,
)
from fcontrol_api.schemas.cegep.missoes import FragMisEmbed, FragMisSchema
from fcontrol_api.schemas.response import (
    ApiErrorResponse,
    ApiPaginatedResponse,
    ApiResponse,
    ResponseStatus,
)
from fcontrol_api.schemas.users import UserPublic
from fcontrol_api.security import (
    ActiveOrg,
    ensure_org_permission_or_owner,
    get_current_user,
    has_org_permission,
    permission_checker,
)
from fcontrol_api.services.comis import (
    CAMPOS_FINANCEIROS_COMISS,
    ROTULOS_CAMPOS_COMISS,
    bloquear_comissionamentos,
    bloquear_militar_comiss,
    buscar_comiss_aberto,
    filtro_missoes_periodo,
    ler_cache_comiss,
    localizar_comiss_por_missao,
    recalcular_cache_comiss,
    validar_fechamento_comiss,
    verificar_comiss_aberto,
    verificar_conflito_comiss,
)
from fcontrol_api.services.comiss_listagem import (
    booleano_do_cache,
    ordenar_comiss,
)
from fcontrol_api.services.custos import custo_missao
from fcontrol_api.services.custos.congelamento import missoes_congeladas
from fcontrol_api.services.custos.historico import registrar_historico
from fcontrol_api.services.logs import log_user_action, missao_snapshot
from fcontrol_api.services.missao import (
    avaliar_missao,
    bloquear_militares,
    bloquear_missoes,
    comiss_afetados_por_missoes,
    mensagem_sem_referencia,
    recalcular_missoes_descongeladas,
    sincronizar_custos_missao,
)
from fcontrol_api.utils.responses import paginated_response, success_response

Session = Annotated[AsyncSession, Depends(get_session)]
CurrentUser = Annotated[User, Depends(get_current_user)]

router = APIRouter(prefix='/comiss', tags=['CEGEP'])

RESOURCE = 'comissionamento'
RESOURCE_MISSAO = 'missao'

# Gating RBAC pelo recurso `comiss` (apoio_avancado tem CRUD; a leitura é
# concedida também a dout/ops). O escopo por org já é feito via active_org.
ViewComiss = Depends(permission_checker('cegep.comiss', 'view'))
CreateComiss = Depends(permission_checker('cegep.comiss', 'create'))
UpdateComiss = Depends(permission_checker('cegep.comiss', 'update'))
DeleteComiss = Depends(permission_checker('cegep.comiss', 'delete'))


async def _exigir_comiss_existente(
    comiss_id: int, active_org: str, session: AsyncSession
) -> None:
    """404 se o comissionamento sumiu enquanto esperava o lock (CC-2).

    Depois do lock o READ COMMITTED devolve o estado atual do banco; a
    entidade pré-carregada pode ser de um comissionamento já excluído.
    """
    with session.no_autoflush:
        existe = await session.scalar(
            select(Comissionamento.id).where(
                Comissionamento.id == comiss_id,
                Comissionamento.uae == active_org,
            )
        )
    if existe is None:
        raise HTTPException(
            status_code=HTTPStatus.NOT_FOUND,
            detail='Comissionamento não encontrado',
        )


async def _ids_missoes_do_periodo(
    comiss: ComissSchema | Comissionamento,
    session: AsyncSession,
    active_org: str,
) -> set[int]:
    with session.no_autoflush:
        ids = await session.scalars(
            select(FragMis.id)
            .join(
                UserFrag,
                and_(
                    UserFrag.frag_id == FragMis.id,
                    UserFrag.user_id == comiss.user_id,
                    UserFrag.sit == 'c',
                ),
            )
            .where(
                filtro_missoes_periodo(
                    active_org, comiss.data_ab, comiss.data_fc
                )
            )
        )
        return set(ids.all())


async def _travar_missoes_do_fechamento(
    comiss: ComissSchema, session: AsyncSession, active_org: str
) -> None:
    """Trava as missões do período e o militar antes do `create` fechado.

    Relê o conjunto depois dos locks: missão que apareceu enquanto esperava
    não está travada e inverteria a ordem global se travada agora (409).
    """
    ids = await _ids_missoes_do_periodo(comiss, session, active_org)
    await bloquear_missoes(ids, session)
    await bloquear_militares([comiss.user_id], session)
    if not await _ids_missoes_do_periodo(comiss, session, active_org) <= ids:
        raise HTTPException(
            status_code=HTTPStatus.CONFLICT,
            detail='As missões foram alteradas. Repita o cadastro.',
        )


def _financeiro_mudou(campo: str, atual, payload: ComissSchema) -> bool:
    novo = getattr(payload, campo)
    if campo in {'valor_aj_ab', 'valor_aj_fc'}:
        # O payload chega em float; compara-se em Decimal com a coluna.
        return Decimal(str(atual)) != Decimal(str(novo))
    return atual != novo


def _comiss_to_dict(c: Comissionamento) -> dict:
    """Snapshot JSON-serializável para auditoria (before/after).

    `user_id` é incluído de propósito: trocar o militar titular do
    comissionamento precisa aparecer no diff.
    """
    return ComissReadSchema.model_validate(c).model_dump(
        mode='json', exclude={'id'}
    )


@router.get(
    '/',
    summary='Listar comissionamentos, com valores e sem as missões',
    response_model=ApiResponse[list[ComissPublic]]
    | ApiPaginatedResponse[ComissPublic],
)
async def get_cmtos(
    session: Session,
    active_org: ActiveOrg,
    current_user: CurrentUser,
    user_id: int | None = None,
    status: str | None = None,
    search: str | None = None,
    pg: str | None = None,
    tipo: str | None = None,
    modulo: str | None = None,
    order_by: ComissOrderBy | None = None,
    direction: Literal['asc', 'desc'] = 'asc',
    page: Annotated[int | None, Query(ge=1, le=10_000)] = None,
    per_page: Annotated[int, Query(ge=1, le=100)] = 20,
):
    """
    Lista comissionamentos com valores pré-calculados do cache.
    Não retorna missões - use GET /{comiss_id} para detalhes.

    Filtros:
    - pg: postos/graduações separados por vírgula (ex: "cp,1t,2t")
    - tipo: "periodo" ou "comparativo"
    - modulo: "sim" ou "nao"
    - order_by/direction: ordenação global; ID desempata os critérios.
    - page/per_page: paginação somente para status fechado. Sem page,
      a lista permanece completa para os consumidores do portal.
    """
    # Self-service: o tripulante lista os PRÓPRIOS comissionamentos
    # (user_id == ele) sem `comiss.view` — usado pelo portal FatBird.
    # Qualquer consulta mais ampla (outro user_id, ou sem filtro → owner_id
    # None) exige a permissão de role na org ativa.
    await ensure_org_permission_or_owner(
        current_user, session, active_org, 'cegep.comiss', 'view', user_id
    )

    query = (
        select(Comissionamento)
        .join(User)
        .where(Comissionamento.uae == active_org)
    )

    if user_id:
        query = query.where(Comissionamento.user_id == user_id)

    if status:
        query = query.where(Comissionamento.status == status)

    if search:
        query = query.where(
            func.unaccent(User.nome_guerra).ilike(func.unaccent(f'%{search}%'))
            | func.unaccent(User.nome_completo).ilike(
                func.unaccent(f'%{search}%')
            )
        )

    if pg:
        pg_list = [p.strip() for p in pg.split(',') if p.strip()]
        if pg_list:
            query = query.where(User.p_g.in_(pg_list))

    # dias_cumprir zerado vale como "sem período", como no fechamento
    # (`meta_cumprida`) e na ordenação da listagem.
    por_periodo = Comissionamento.dias_cumprir.isnot(None) & (
        Comissionamento.dias_cumprir != 0
    )
    if tipo == 'periodo':
        query = query.where(por_periodo)
    elif tipo == 'comparativo':
        query = query.where(~por_periodo)

    if modulo == 'sim':
        query = query.where(booleano_do_cache('modulo').is_(True))
    elif modulo == 'nao':
        query = query.where(booleano_do_cache('modulo').is_not(True))

    paginado = status == 'fechado' and page is not None
    total = 0
    if paginado:
        total = await session.scalar(
            select(func.count()).select_from(query.subquery())
        )

    query = ordenar_comiss(query, order_by, direction)
    if paginado:
        query = query.offset((page - 1) * per_page).limit(per_page)

    result = await session.scalars(query)
    comiss_list = result.all()

    response = []
    for comiss in comiss_list:
        cache = ler_cache_comiss(comiss.cache_calc)
        base = ComissReadSchema.model_validate(comiss)
        response.append(
            ComissPublic(
                id=base.id,
                status=base.status,
                dep=base.dep,
                data_ab=base.data_ab,
                qtd_aj_ab=base.qtd_aj_ab,
                valor_aj_ab=base.valor_aj_ab,
                data_fc=base.data_fc,
                qtd_aj_fc=base.qtd_aj_fc,
                valor_aj_fc=base.valor_aj_fc,
                dias_cumprir=base.dias_cumprir,
                doc_prop=base.doc_prop,
                doc_aut=base.doc_aut,
                doc_enc=base.doc_enc,
                user=UserPublic.model_validate(comiss.user),
                dias_comp=cache['dias_comp'],
                diarias_comp=cache['diarias_comp'],
                vals_comp=cache['vals_comp'],
                modulo=cache['modulo'],
                completude=cache['completude'],
                missoes_count=cache['missoes_count'],
                cache_inconsistente=cache['cache_inconsistente'],
            )
        )

    if paginado:
        return paginated_response(response, total, page, per_page)
    return success_response(data=response)


@router.get(
    '/summary',
    summary='Obter resumo orçamentário dos comissionamentos do ano',
    response_model=ApiResponse[ComissSummaryResponse],
    responses={
        HTTPStatus.BAD_REQUEST: {
            'model': ApiErrorResponse,
            'description': 'Sem organização ativa',
        },
    },
)
async def get_summary(
    session: Session,
    ano: Annotated[int, Query(description='Ano de abertura ou de fechamento')],
    active_org: ActiveOrg,
    current_user: CurrentUser,
):
    """Retorna teto, gasto, previsão e comissionamentos do ano escolhido.

    Exige `cegep.orcamento.view` ou `cegep.comiss.propostas.view`: a página
    da proposta compara os cenários com os mesmos números.
    `cegep.comiss.view` não basta.
    """
    if not (
        await has_org_permission(
            current_user, session, active_org, 'cegep.orcamento', 'view'
        )
        or await has_org_permission(
            current_user, session, active_org, 'cegep.comiss.propostas', 'view'
        )
    ):
        raise HTTPException(
            status_code=HTTPStatus.FORBIDDEN,
            detail='Permissão negada: cegep.orcamento.view',
        )

    query = (
        select(Comissionamento)
        .join(User)
        .where(
            Comissionamento.uae == active_org,
            (func.extract('year', Comissionamento.data_ab) == ano)
            | (func.extract('year', Comissionamento.data_fc) == ano),
        )
        .order_by(Comissionamento.data_ab.desc())
    )

    result = await session.scalars(query)
    comiss_list = result.all()

    orcamento = await session.scalar(
        select(OrcamentoAnual).where(
            OrcamentoAnual.ano_ref == ano,
            OrcamentoAnual.uae == active_org,
        )
    )

    orc_total = orcamento.total if orcamento else 0.0
    orc_abertura = orcamento.abertura if orcamento else 0.0
    orc_fechamento = orcamento.fechamento if orcamento else 0.0

    soma_ab = Decimal('0')
    soma_fc = Decimal('0')
    previsao_fc = Decimal('0')

    response_comiss = []

    for comiss in comiss_list:
        if comiss.data_ab and comiss.data_ab.year == ano:
            soma_ab += Decimal(str(comiss.valor_aj_ab or 0))

        if comiss.data_fc and comiss.data_fc.year == ano:
            if comiss.status == 'fechado':
                soma_fc += Decimal(str(comiss.valor_aj_fc or 0))
            else:
                previsao_fc += Decimal(str(comiss.valor_aj_fc or 0))

        cache = ler_cache_comiss(comiss.cache_calc)
        base = ComissReadSchema.model_validate(comiss)
        response_comiss.append(
            ComissPublic(
                id=base.id,
                status=base.status,
                dep=base.dep,
                data_ab=base.data_ab,
                qtd_aj_ab=base.qtd_aj_ab,
                valor_aj_ab=base.valor_aj_ab,
                data_fc=base.data_fc,
                qtd_aj_fc=base.qtd_aj_fc,
                valor_aj_fc=base.valor_aj_fc,
                dias_cumprir=base.dias_cumprir,
                doc_prop=base.doc_prop,
                doc_aut=base.doc_aut,
                doc_enc=base.doc_enc,
                user=UserPublic.model_validate(comiss.user),
                completude=cache['completude'],
                modulo=cache['modulo'],
                cache_inconsistente=cache['cache_inconsistente'],
            )
        )

    data = ComissSummaryResponse(
        orcamento_id=orcamento.id if orcamento else None,
        fechamento=ComissFechamento(
            soma=soma_fc,
            previsao=previsao_fc,
            orcamento=orc_fechamento,
        ),
        abertura=ComissAbertura(
            soma=soma_ab,
            orcamento=orc_abertura,
        ),
        total=ComissSummaryTotal(
            soma_abertura=soma_ab,
            soma_fechamento=soma_fc,
            soma=soma_ab + soma_fc,
            previsao=previsao_fc,
            orcamento=orc_total,
        ),
        comissionamentos=response_comiss,
    )

    return success_response(data=data)


@router.get(
    '/aberto',
    summary='Consultar o comissionamento aberto de um militar',
    response_model=ApiResponse[ComissAberto | None],
    dependencies=[CreateComiss],
    responses={
        HTTPStatus.BAD_REQUEST: {
            'model': ApiErrorResponse,
            'description': 'Sem organização ativa',
        },
    },
)
async def get_comiss_aberto(
    session: Session,
    active_org: ActiveOrg,
    user_id: Annotated[
        int, Query(ge=1, le=2_147_483_647, description='Militar a consultar')
    ],
):
    """Informa se o militar já tem comissionamento aberto, para o cadastro.

    Exige a permissão `cegep.comiss.create` na organização ativa. Considera
    todas as organizações, como a criação: `data` é `null` se o militar está
    livre (ou não existe). Se o aberto é de outra organização, `id` e
    `data_ab` vêm nulos; havendo mais de um, o da organização ativa tem
    preferência. Só consulta: a criação confere de novo.
    """
    aberto = await buscar_comiss_aberto(
        user_id, session, preferir_org=active_org
    )
    if aberto is None:
        return success_response(data=None)

    da_org = aberto.uae == active_org
    return success_response(
        data=ComissAberto(
            id=aberto.id if da_org else None,
            data_ab=aberto.data_ab if da_org else None,
        )
    )


@router.get(
    '/{comiss_id}',
    summary='Obter comissionamento com missões e histórico',
    response_model=ApiResponse[ComissDetail],
)
async def get_cmto_by_id(
    comiss_id: int,
    session: Session,
    active_org: ActiveOrg,
    current_user: CurrentUser,
):
    """
    Retorna um comissionamento com todas as missões e o histórico de auditoria.
    """
    comiss = await session.scalar(
        select(Comissionamento).where(
            Comissionamento.id == comiss_id,
            Comissionamento.uae == active_org,
        )
    )

    if not comiss:
        raise HTTPException(
            status_code=HTTPStatus.NOT_FOUND,
            detail='Comissionamento não encontrado',
        )

    # Self-service: o dono vê o próprio comissionamento (portal FatBird)
    # sem `comiss.view`; terceiros exigem a permissão de role na org ativa.
    await ensure_org_permission_or_owner(
        current_user,
        session,
        active_org,
        'cegep.comiss',
        'view',
        comiss.user_id,
    )

    cache = ler_cache_comiss(comiss.cache_calc)
    base = ComissReadSchema.model_validate(comiss)

    missoes_query = (
        select(FragMis, UserFrag)
        .join(
            UserFrag,
            and_(
                UserFrag.user_id == comiss.user_id,
                UserFrag.sit == 'c',
                UserFrag.frag_id == FragMis.id,
            ),
        )
        # users carregados (selectin) para a verificação de integridade
        # por hash de cada missão na abertura do comissionamento
        .options(selectinload(FragMis.users))
        .execution_options(populate_existing=True)
        .where(
            filtro_missoes_periodo(comiss.uae, comiss.data_ab, comiss.data_fc)
        )
        .order_by(FragMis.afast, FragMis.id)
    )

    result = await session.execute(missoes_query)
    registros = result.all()

    # A situação do custo (hash dos inputs, formato e versão) vem do
    # `avaliar_cache`; missão congelada aceita cache de fórmula anterior.
    congeladas = await missoes_congeladas(
        [missao.id for missao, _ in registros], session
    )
    missoes = []
    for missao, user_frag in registros:
        mis_dict = FragMisSchema.model_validate(missao).model_dump(
            exclude={'users'}
        )
        avaliacao = await avaliar_missao(
            missao, session, congelada=missao.id in congeladas
        )
        mis_dict = custo_missao(
            user_frag.p_g, user_frag.sit, mis_dict, avaliacao
        )
        missoes.append(FragMisEmbed.model_validate(mis_dict))

    # Integridade dos agregados: o cache persistido (vals_comp/dias_comp/
    # diarias_comp/missoes_count) deve coincidir com a soma ao vivo das
    # missões recém-computadas. Divergência => cache obsoleto (ex.:
    # recálculo não disparado após mudança numa missão) ou alguma missão
    # com custo individual desatualizado. A verificação é do backend (dono
    # do cache); o frontend apenas exibe a flag resultante.
    vals_live = round(sum(m.valor_total for m in missoes), 2)
    dias_live = sum(m.dias for m in missoes)
    diarias_live = sum(m.diarias for m in missoes)

    # Agregado que não valida como v2 já vem sinalizado (e os campos lidos
    # são só zeros ou valores antigos): `or` curto-circuita a comparação.
    cache_inconsistente = (
        cache['cache_inconsistente']
        or any(m.custo_inconsistente for m in missoes)
        or cache['missoes_count'] != len(missoes)
        or dias_live != cache['dias_comp']
        or abs(vals_live - cache['vals_comp']) > 0.01
        or abs(diarias_live - cache['diarias_comp']) > 0.01
    )

    logs_query = (
        select(UserActionLog)
        .options(selectinload(UserActionLog.user))
        .where(
            UserActionLog.resource == RESOURCE,
            UserActionLog.resource_id == comiss_id,
        )
        .order_by(UserActionLog.timestamp.desc(), UserActionLog.id.desc())
        .limit(100)
    )

    logs_result = await session.scalars(logs_query)
    logs = []
    for log in logs_result.all():
        try:
            before = json.loads(log.before) if log.before else None
        except (json.JSONDecodeError, TypeError):
            before = None
        try:
            after = json.loads(log.after) if log.after else None
        except (json.JSONDecodeError, TypeError):
            after = None
        logs.append(
            ComissLogOut(
                id=log.id,
                user=UserPublic.model_validate(log.user),
                action=log.action,
                before=before,
                after=after,
                timestamp=log.timestamp,
            )
        )

    detail = ComissDetail(
        id=base.id,
        status=base.status,
        dep=base.dep,
        data_ab=base.data_ab,
        qtd_aj_ab=base.qtd_aj_ab,
        valor_aj_ab=base.valor_aj_ab,
        data_fc=base.data_fc,
        qtd_aj_fc=base.qtd_aj_fc,
        valor_aj_fc=base.valor_aj_fc,
        dias_cumprir=base.dias_cumprir,
        doc_prop=base.doc_prop,
        doc_aut=base.doc_aut,
        doc_enc=base.doc_enc,
        user=UserPublic.model_validate(comiss.user),
        dias_comp=cache['dias_comp'],
        diarias_comp=cache['diarias_comp'],
        vals_comp=cache['vals_comp'],
        modulo=cache['modulo'],
        completude=cache['completude'],
        missoes_count=len(missoes),
        cache_inconsistente=cache_inconsistente,
        missoes=missoes,
        logs=logs,
    )

    return success_response(data=detail)


@router.post(
    '/',
    summary='Criar comissionamento',
    response_model=ApiResponse[None],
    dependencies=[CreateComiss],
    responses={
        HTTPStatus.BAD_REQUEST: {
            'model': ApiErrorResponse,
            'description': (
                'Sem organização ativa; militar já com comissionamento '
                'aberto; período em conflito com outro do militar; criação '
                'fechada sem atender às regras de fechamento'
            ),
        },
        HTTPStatus.NOT_FOUND: {
            'model': ApiErrorResponse,
            'description': 'Militar não encontrado',
        },
        HTTPStatus.CONFLICT: {
            'model': ApiErrorResponse,
            'description': (
                'Criação fechada: as missões do período mudaram durante o '
                'cadastro; repita'
            ),
        },
    },
)
async def create_cmto(
    session: Session,
    current_user: CurrentUser,
    active_org: ActiveOrg,
    comiss: ComissSchema,
):
    """Cria o comissionamento de um militar na organização ativa.

    Exige a permissão `cegep.comiss.create`. Cada militar tem no máximo um
    comissionamento aberto, e os períodos não se sobrepõem, considerando
    todas as organizações. Com `status` `fechado`, as regras de fechamento
    são validadas: missões no período, meta cumprida, custos conferidos e
    `data_fc` igual ao regresso da última missão.
    """
    if comiss.status == 'fechado':
        # O comissionamento novo só fica visível no commit; sem estes locks,
        # exclusão ou edição de missão confirmariam entre a leitura das
        # missões e o commit, e o retrato nasceria desatualizado. Mesma
        # ordem global: referências -> missões -> militares -> comissões.
        await _travar_missoes_do_fechamento(comiss, session, active_org)
    await bloquear_militar_comiss(comiss.user_id, session)
    await verificar_comiss_aberto(comiss.user_id, session)

    await verificar_conflito_comiss(
        comiss.user_id, comiss.data_ab, comiss.data_fc, session, active_org
    )

    comiss_data = ComissSchema.model_validate(comiss).model_dump(
        exclude={'id'}
    )
    new_comiss = Comissionamento(**comiss_data, uae=active_org)
    session.add(new_comiss)
    await session.flush()

    if new_comiss.status == 'fechado':
        await validar_fechamento_comiss(new_comiss, session)
    else:
        await recalcular_cache_comiss(new_comiss.id, session)

    await log_user_action(
        session=session,
        user_id=current_user.id,
        action='create',
        resource=RESOURCE,
        resource_id=new_comiss.id,
        before=None,
        after=_comiss_to_dict(new_comiss),
    )

    await session.commit()

    return success_response(message='Comissionamento criado com sucesso')


@router.put(
    '/{comiss_id}',
    summary='Atualizar comissionamento',
    response_model=ApiResponse[None],
    dependencies=[UpdateComiss],
    responses={
        HTTPStatus.BAD_REQUEST: {
            'model': ApiErrorResponse,
            'description': (
                'Sem organização ativa; `id` diferente do da URL; titular '
                'alterado; militar já com outro comissionamento aberto; '
                'período em conflito ou que deixa missões de fora; '
                'fechamento sem atender às regras'
            ),
        },
        HTTPStatus.NOT_FOUND: {
            'model': ApiErrorResponse,
            'description': 'Comissionamento não encontrado na organização',
        },
        HTTPStatus.CONFLICT: {
            'model': ApiErrorResponse,
            'description': (
                'Alteração financeira em comissionamento fechado; dados '
                'mudaram durante a reabertura (repita)'
            ),
        },
    },
)
async def update_cmto(
    comiss_id: int,
    session: Session,
    current_user: CurrentUser,
    active_org: ActiveOrg,
    comiss: ComissSchema,
):
    """Atualiza um comissionamento da organização ativa.

    Exige a permissão `cegep.comiss.update`. Envie o objeto completo; o titular
    não muda. Fechado que continua fechado não aceita mudança em datas,
    quantidades, valores nem dias. Passar a `fechado` valida as regras de
    fechamento; reabrir recalcula os custos das missões que deixam de estar
    congeladas e avisa em `message` as que ficaram sem valor vigente.
    """
    db_comiss = await session.scalar(
        select(Comissionamento).where(
            Comissionamento.id == comiss_id,
            Comissionamento.uae == active_org,
        )
    )

    if not db_comiss:
        raise HTTPException(
            status_code=HTTPStatus.NOT_FOUND,
            detail='Comissionamento não encontrado',
        )

    if comiss.id is not None and comiss.id != comiss_id:
        raise HTTPException(
            status_code=HTTPStatus.BAD_REQUEST,
            detail='ID do payload diverge do comissionamento solicitado',
        )
    if comiss.user_id != db_comiss.user_id:
        raise HTTPException(
            status_code=HTTPStatus.BAD_REQUEST,
            detail='O titular do comissionamento não pode ser alterado',
        )
    # Reabrir recalcula as missões que o fechamento congelava: referências,
    # missões e militar entram antes do comissionamento, na ordem global
    # (a mesma do `create` fechado). Quem decide é a leitura sem lock; o
    # estado relido depois dos locks confere a previsão (409 se divergir).
    reabre_previsto = (
        db_comiss.status == 'fechado' and comiss.status == 'aberto'
    )
    missoes_travadas: set[int] = set()
    comiss_travados = {comiss_id}
    if reabre_previsto:
        missoes_travadas = await _ids_missoes_do_periodo(
            db_comiss, session, active_org
        )
        await bloquear_missoes(missoes_travadas, session)
        await bloquear_militares([db_comiss.user_id], session)
        comiss_travados |= await comiss_afetados_por_missoes(
            missoes_travadas, session
        )
    await bloquear_militar_comiss(db_comiss.user_id, session)
    await bloquear_comissionamentos(comiss_travados, session)
    await _exigir_comiss_existente(comiss_id, active_org, session)
    # `bloquear_comissionamentos` já trouxe o estado atual do banco.
    reabre = db_comiss.status == 'fechado' and comiss.status == 'aberto'
    if reabre:
        missoes_agora = await _ids_missoes_do_periodo(
            db_comiss, session, active_org
        )
        if (
            not reabre_previsto
            or not missoes_agora <= missoes_travadas
            or not await comiss_afetados_por_missoes(missoes_agora, session)
            <= comiss_travados
        ):
            raise HTTPException(
                status_code=HTTPStatus.CONFLICT,
                detail='O comissionamento foi alterado. Repita a operação.',
            )
    mantem_fechado = db_comiss.status == 'fechado' == comiss.status
    if mantem_fechado:
        # O fechado é um retrato: documentos mudam, o financeiro não.
        alterados = [
            ROTULOS_CAMPOS_COMISS[campo]
            for campo in CAMPOS_FINANCEIROS_COMISS
            if campo in comiss.model_fields_set
            and _financeiro_mudou(campo, getattr(db_comiss, campo), comiss)
        ]
        if alterados:
            raise HTTPException(
                status_code=HTTPStatus.CONFLICT,
                detail=(
                    'Comissionamento fechado: reabra para alterar '
                    + ', '.join(alterados)
                ),
            )
    if comiss.status == 'aberto':
        await verificar_comiss_aberto(comiss.user_id, session, comiss_id)

    await verificar_conflito_comiss(
        comiss.user_id,
        comiss.data_ab,
        comiss.data_fc,
        session,
        active_org,
        comiss_id,
    )

    mis_comiss = await session.scalars(
        select(FragMis, Comissionamento)
        .join(
            UserFrag,
            and_(
                UserFrag.user_id == Comissionamento.user_id,
                UserFrag.sit == 'c',
            ),
        )
        .join(
            FragMis,
            and_(
                FragMis.id == UserFrag.frag_id,
                filtro_missoes_periodo(
                    Comissionamento.uae,
                    Comissionamento.data_ab,
                    Comissionamento.data_fc,
                ),
            ),
        )
        .where(Comissionamento.id == comiss_id)
    )
    mis_comiss = mis_comiss.all()

    mis_update_comiss = await session.scalars(
        select(FragMis, Comissionamento)
        .join(
            UserFrag,
            and_(
                UserFrag.user_id == Comissionamento.user_id,
                UserFrag.sit == 'c',
            ),
        )
        .join(
            FragMis,
            and_(
                FragMis.id == UserFrag.frag_id,
                filtro_missoes_periodo(
                    Comissionamento.uae, comiss.data_ab, comiss.data_fc
                ),
            ),
        )
        .where(Comissionamento.id == comiss_id)
    )
    mis_update_comiss = mis_update_comiss.all()

    mis_not_found: list[FragMis] = []
    for mis in mis_comiss:
        try:
            mis_update_comiss.index(mis)
        except ValueError:
            mis_not_found.append(mis)

    if mis_not_found:
        msg = 'As seguintes missões ficarão fora do escopo:'

        for mis in mis_not_found:
            afast_br = mis.afast.strftime('%d/%m/%Y')
            msg += f'\n- {mis.tipo_doc} {mis.n_doc} {afast_br}'.upper()

        raise HTTPException(
            status_code=HTTPStatus.BAD_REQUEST,
            detail=msg,
        )

    before = _comiss_to_dict(db_comiss)

    # Missões que este fechamento congelava: depois da mudança de status só
    # as que nenhum outro fechado cobre deixam de ser retrato.
    congeladas_por_este: list[int] = []
    if reabre:
        congeladas_por_este = sorted(
            missao_id
            for missao_id, ids in (
                await missoes_congeladas(sorted(missoes_travadas), session)
            ).items()
            if comiss_id in ids
        )

    for key, value in comiss.model_dump(
        exclude_unset=True, exclude={'id'}
    ).items():
        setattr(db_comiss, key, value)

    await session.flush()

    resultado_reabertura: dict = {}
    if reabre:
        ainda_congeladas = await missoes_congeladas(
            congeladas_por_este, session
        )
        resultado_reabertura = await recalcular_missoes_descongeladas(
            [m for m in congeladas_por_este if m not in ainda_congeladas],
            session,
            user_id=current_user.id,
            comiss_travados=comiss_travados,
            comiss_reaberto=comiss_id,
        )

    # Recalcula o cache (completude, etc.) para refletir mudanças em
    # dias_cumprir/datas. No fechamento, validar_fechamento_comiss já
    # recalcula antes de validar. Fechado que continua fechado só mudou
    # documentos: nem revalida nem recalcula (o cache é o retrato). Na
    # reabertura, as missões descongeladas já foram recalculadas acima e
    # este reagrega o próprio comissionamento.
    if not mantem_fechado:
        if db_comiss.status == 'fechado':
            await validar_fechamento_comiss(db_comiss, session)
        else:
            await recalcular_cache_comiss(comiss_id, session)

    after = _comiss_to_dict(db_comiss)

    if before != after:
        await log_user_action(
            session=session,
            user_id=current_user.id,
            action='update',
            resource=RESOURCE,
            resource_id=comiss_id,
            before=before,
            after=after,
        )

    await session.commit()
    await session.refresh(db_comiss)

    return success_response(
        message='Comissionamento atualizado com sucesso'
        + mensagem_sem_referencia(resultado_reabertura)
    )


async def _missoes_bloqueadas(
    comiss_id: int,
    registros: list,
    missoes_carregadas: dict[int, FragMis],
    session: AsyncSession,
) -> tuple[dict[int, list[int]], dict[int, list[int]]]:
    """Missões que impedem a exclusão do comissionamento (E8).

    Devolve `(congeladas, bloqueadas)`, ambos `{missao_id: ids dos OUTROS
    comissionamentos fechados que a mantêm congelada}`: `congeladas` traz
    toda missão congelada por outro; `bloqueadas`, só as que recusam a
    exclusão. Excluir o militar muda o hash da missão se ninguém
    mais dela tem o mesmo (p_g, 'c'): nesse caso a exclusão é recusada.
    Combinação compartilhada: o hash não muda e a missão não bloqueia.
    Leitura pura, sem locks; `missoes_carregadas` precisa ter `users`.
    A prévia agrega a mensagem de propósito (o front lê `bloqueada_por`,
    não o texto); o 409 lista uma linha por missão.
    """
    congeladas = {
        frag_id: outros
        for frag_id, ids in (
            await missoes_congeladas(
                list({missao.id for missao, _ in registros}), session
            )
        ).items()
        if (outros := [c for c in ids if c != comiss_id])
    }
    bloqueadas: dict[int, list[int]] = {}
    for missao, user_frag in registros:
        if missao.id not in congeladas:
            continue
        outros_c = [
            u
            for u in missoes_carregadas[missao.id].users
            if u.id != user_frag.id and u.sit == 'c' and u.p_g == user_frag.p_g
        ]
        if not outros_c:
            bloqueadas[missao.id] = congeladas[missao.id]
    return congeladas, bloqueadas


@router.delete(
    '/{comiss_id}',
    summary='Excluir comissionamento, com prévia opcional',
    response_model=ApiResponse[ComissDeletePreview | None],
    dependencies=[DeleteComiss],
)
async def delete_cmto(
    comiss_id: int,
    session: Session,
    active_org: ActiveOrg,
    current_user: CurrentUser,
    confirm: bool = False,
    preview: bool = False,
):
    # Antes de qualquer leitura ou escrita: os dois modos se excluem.
    if preview and confirm:
        raise HTTPException(
            status_code=HTTPStatus.BAD_REQUEST,
            detail='Use preview ou confirm, não os dois.',
        )

    db_comiss = await session.scalar(
        select(Comissionamento).where(
            Comissionamento.id == comiss_id,
            Comissionamento.uae == active_org,
        )
    )

    if not db_comiss:
        raise HTTPException(
            status_code=HTTPStatus.NOT_FOUND,
            detail='Comissionamento não encontrado',
        )

    missoes_query = (
        select(FragMis, UserFrag)
        .join(
            UserFrag,
            and_(
                UserFrag.frag_id == FragMis.id,
                UserFrag.user_id == db_comiss.user_id,
                UserFrag.sit == 'c',
            ),
        )
        .order_by(FragMis.afast)
    )

    result = await session.execute(
        missoes_query.where(
            filtro_missoes_periodo(
                db_comiss.uae, db_comiss.data_ab, db_comiss.data_fc
            )
        )
    )
    registros = result.all()

    # Só-prévia sem missões: nunca exclui nem toma lock.
    if preview and not registros:
        return ApiResponse(
            status=ResponseStatus.SUCCESS,
            data=ComissDeletePreview(missoes_count=0, missoes=[]),
            message='Este comissionamento não possui missões vinculadas.',
        )

    # Sem missoes → deleta direto (+ limpa logs)
    if not registros:
        await bloquear_comissionamentos([comiss_id], session)
        await _exigir_comiss_existente(comiss_id, active_org, session)
        if (
            await session.execute(
                missoes_query.where(
                    filtro_missoes_periodo(
                        db_comiss.uae, db_comiss.data_ab, db_comiss.data_fc
                    )
                )
            )
        ).first():
            raise HTTPException(
                status_code=HTTPStatus.CONFLICT,
                detail='As missões foram alteradas. Repita a exclusão.',
            )
        await session.execute(
            delete(UserActionLog).where(
                UserActionLog.resource == RESOURCE,
                UserActionLog.resource_id == comiss_id,
            )
        )
        await session.delete(db_comiss)
        await session.commit()
        return success_response(message='Comissionamento deletado com sucesso')

    # Com missoes, sem confirmacao (ou só-prévia) → preview
    if preview or not confirm:
        # Mesma regra do 409 da confirmação, só leitura (sem locks).
        missoes_previa = {
            m.id: m
            for m in (
                await session.scalars(
                    select(FragMis)
                    .options(selectinload(FragMis.users))
                    .where(FragMis.id.in_({mis.id for mis, _ in registros}))
                    .execution_options(populate_existing=True)
                )
            ).all()
        }
        _, bloqueadas = await _missoes_bloqueadas(
            comiss_id, registros, missoes_previa, session
        )
        missoes_preview = [
            ComissMissaoPreview(
                id=missao.id,
                tipo_doc=missao.tipo_doc,
                n_doc=missao.n_doc,
                desc=missao.desc,
                afast=missao.afast,
                regres=missao.regres,
                bloqueada_por=bloqueadas.get(missao.id, []),
            )
            for missao, _ in registros
        ]
        mensagem = (
            f'Este comissionamento possui '
            f'{len(missoes_preview)} missão(ões) '
            f'vinculada(s). '
        )
        if bloqueadas:
            fechados = sorted({c for ids in bloqueadas.values() for c in ids})
            mensagem += (
                'A exclusão será recusada enquanto o(s) comissionamento(s) '
                f'fechado(s) ({", ".join(str(c) for c in fechados)}) '
                'não for(em) reaberto(s).'
            )
        else:
            mensagem += 'Confirme para prosseguir com a exclusão.'

        return ApiResponse(
            status=ResponseStatus.WARNING,
            data=ComissDeletePreview(
                missoes_count=len(missoes_preview),
                missoes=missoes_preview,
            ),
            message=mensagem,
        )

    # Com confirmacao → cascade delete + limpa logs
    # Carrega as missões afetadas com os militares já resolvidos (users é
    # lazy='noload') ANTES de desvincular, para os snapshots de auditoria
    # abaixo não dispararem lazy-load fora do greenlet.
    frag_ids_registro = {missao.id for missao, _ in registros}
    await bloquear_missoes(frag_ids_registro, session)
    registros = (
        await session.execute(
            missoes_query.where(
                filtro_missoes_periodo(
                    db_comiss.uae, db_comiss.data_ab, db_comiss.data_fc
                )
            ).execution_options(populate_existing=True)
        )
    ).all()
    locked_mission_ids = frag_ids_registro
    frag_ids_registro = {missao.id for missao, _ in registros}
    if not frag_ids_registro.issubset(locked_mission_ids):
        raise HTTPException(
            status_code=HTTPStatus.CONFLICT,
            detail='As missões foram alteradas. Repita a exclusão.',
        )
    missoes_carregadas = {
        m.id: m
        for m in (
            await session.scalars(
                select(FragMis)
                .options(selectinload(FragMis.users))
                .where(FragMis.id.in_(frag_ids_registro))
                .execution_options(populate_existing=True)
            )
        ).all()
    }

    # A sincronização das sobreviventes pode atingir vários comissionamentos.
    # Bloqueia o conjunto antes de remover participantes, na mesma ordem dos
    # demais escritores do cache.
    comiss_ids = {comiss_id}
    for missao in missoes_carregadas.values():
        for uf in missao.users:
            if uf.sit == 'c':
                comiss_ids.update(
                    await localizar_comiss_por_missao(
                        uf.user_id,
                        missao.afast.date(),
                        missao.regres.date(),
                        session,
                        active_org,
                    )
                )
    await bloquear_comissionamentos(comiss_ids, session)
    await _exigir_comiss_existente(comiss_id, active_org, session)

    # A espera pode ter deixado os participantes pré-carregados obsoletos.
    # Releitura é obrigatória antes dos snapshots e da remoção: duas
    # exclusões concorrentes não podem recalcular com o militar já removido.
    registros = (
        await session.execute(
            missoes_query.where(
                filtro_missoes_periodo(
                    db_comiss.uae, db_comiss.data_ab, db_comiss.data_fc
                )
            ).execution_options(populate_existing=True)
        )
    ).all()
    frag_ids_registro = {missao.id for missao, _ in registros}
    if not frag_ids_registro.issubset(locked_mission_ids):
        raise HTTPException(
            status_code=HTTPStatus.CONFLICT,
            detail='As missões foram alteradas. Repita a exclusão.',
        )
    missoes_carregadas = {
        m.id: m
        for m in (
            await session.scalars(
                select(FragMis)
                .options(selectinload(FragMis.users))
                .where(FragMis.id.in_(frag_ids_registro))
                .execution_options(populate_existing=True)
            )
        ).all()
    }
    fresh_ids = {comiss_id}
    for missao in missoes_carregadas.values():
        for uf in missao.users:
            if uf.sit == 'c':
                fresh_ids.update(
                    await localizar_comiss_por_missao(
                        uf.user_id,
                        missao.afast.date(),
                        missao.regres.date(),
                        session,
                        active_org,
                    )
                )
    if not fresh_ids.issubset(comiss_ids):
        # Adquirir locks menores agora inverteria a ordem global. A
        # transação é revertida e uma nova tentativa lê o conjunto atual.
        raise HTTPException(
            status_code=HTTPStatus.CONFLICT,
            detail='Os participantes foram alterados. Repita a exclusão.',
        )

    # Missão congelada por OUTRO comissionamento fechado não pode mudar
    # (E8): ver `_missoes_bloqueadas`.
    congeladas, bloqueadas = await _missoes_bloqueadas(
        comiss_id, registros, missoes_carregadas, session
    )
    bloqueios = []
    for missao, _ in registros:
        if missao.id in bloqueadas:
            ids = ', '.join(str(c) for c in bloqueadas[missao.id])
            bloqueios.append(
                f'Missão {missao.tipo_doc} {missao.n_doc} vinculada ao '
                f'comissionamento fechado ({ids}); reabra-o para excluir '
                'este comissionamento.'
            )
    if bloqueios:
        raise HTTPException(
            status_code=HTTPStatus.CONFLICT, detail='\n'.join(bloqueios)
        )

    snapshots_antes: dict[int, dict] = {}
    militares_restantes: dict[int, list[UserFrag]] = {}
    frag_ids = set()
    for missao, user_frag in registros:
        missao_carregada = missoes_carregadas[missao.id]
        snapshots_antes[missao.id] = missao_snapshot(
            missao_carregada,
            missao_carregada.users,
            missao_carregada.pernoites,
            missao_carregada.etiquetas,
        )
        militares_restantes[missao.id] = [
            u for u in missao_carregada.users if u.id != user_frag.id
        ]
        frag_ids.add(missao.id)
        await session.delete(user_frag)

    await session.flush()

    removed_count = len(frag_ids)
    orphan_count = 0

    for frag_id in frag_ids:
        remaining = await session.scalar(
            select(func.count(UserFrag.id)).where(
                UserFrag.frag_id == frag_id,
            )
        )
        missao_carregada = missoes_carregadas[frag_id]
        if remaining == 0:
            await log_user_action(
                session=session,
                user_id=current_user.id,
                action='delete',
                resource=RESOURCE_MISSAO,
                resource_id=frag_id,
                before=snapshots_antes[frag_id],
                after=None,
            )
            # Sem participante o custo some com a missão: o histórico
            # registra a queda, como na exclusão direta da missão.
            await registrar_historico(
                session,
                frag_id,
                missao_carregada.custos,
                {},
                'exclusao_comiss',
                current_user.id,
            )
            await session.delete(missao_carregada)
            orphan_count += 1
        else:
            if frag_id not in congeladas:
                await sincronizar_custos_missao(
                    missao_carregada,
                    militares_restantes[frag_id],
                    missao_carregada.pernoites,
                    session,
                    active_org,
                    comiss_travados=comiss_ids,
                    user_id=current_user.id,
                    origem='exclusao_comiss',
                )
            after_snapshot = missao_snapshot(
                missao_carregada,
                militares_restantes[frag_id],
                missao_carregada.pernoites,
                missao_carregada.etiquetas,
            )
            await log_user_action(
                session=session,
                user_id=current_user.id,
                action='update',
                resource=RESOURCE_MISSAO,
                resource_id=frag_id,
                before=snapshots_antes[frag_id],
                after=after_snapshot,
            )

    await session.execute(
        delete(UserActionLog).where(
            UserActionLog.resource == RESOURCE,
            UserActionLog.resource_id == comiss_id,
        )
    )

    await session.delete(db_comiss)
    await session.commit()

    parts = ['Comissionamento deletado']
    if removed_count:
        parts.append(f'{removed_count} missão(ões) desvinculada(s)')
    if orphan_count:
        parts.append(f'{orphan_count} missão(ões) órfã(s) removida(s)')

    return success_response(message='. '.join(parts) + '.')
