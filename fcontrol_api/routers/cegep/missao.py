import json
from datetime import date, datetime, time
from http import HTTPStatus
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import delete, func
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.future import select
from sqlalchemy.orm import selectinload

from fcontrol_api.database import get_session
from fcontrol_api.enums.posto_grad import PostoGradEnum
from fcontrol_api.models.cegep.comiss import Comissionamento
from fcontrol_api.models.cegep.missoes import (
    FragEtiqueta,
    FragMis,
    PernoiteFrag,
    UserFrag,
)
from fcontrol_api.models.security.logs import UserActionLog
from fcontrol_api.models.shared.estados_cidades import Cidade
from fcontrol_api.models.shared.users import User
from fcontrol_api.schemas.cegep.missoes import (
    FragMisSchema,
    MissaoDetail,
    MissaoLogOut,
    MissoesFilterParams,
    PernoiteFragMis,
    PostoMissaoOut,
    PostosMissaoInput,
    UserFragMis,
)
from fcontrol_api.schemas.response import (
    ApiErrorResponse,
    ApiPaginatedResponse,
    ApiResponse,
)
from fcontrol_api.schemas.users import UserPublic
from fcontrol_api.security import (
    ActiveOrg,
    get_current_user,
    permission_checker,
)
from fcontrol_api.services.comis import (
    bloquear_comissionamentos,
    localizar_comiss_por_footprints,
    recalcular_cache_comiss,
    verificar_usrs_comiss,
)
from fcontrol_api.services.custos.congelamento import missoes_congeladas
from fcontrol_api.services.custos.historico import registrar_historico
from fcontrol_api.services.custos.leitura import resumo_custos_missao
from fcontrol_api.services.logs import log_user_action, missao_snapshot
from fcontrol_api.services.missao import (
    adicionar_missao,
    avaliar_missao,
    bloquear_militares,
    bloquear_missoes,
    consultar_militares,
    exigir_missao_descongelada,
    sincronizar_custos_missao,
    validar_regras_missao,
    verificar_conflitos,
)
from fcontrol_api.services.posto_missao import aplicar_postos
from fcontrol_api.utils.responses import paginated_response, success_response

Session = Annotated[AsyncSession, Depends(get_session)]
CurrentUser = Annotated[User, Depends(get_current_user)]

router = APIRouter(prefix='/missoes', tags=['CEGEP'])

RESOURCE = 'missao'

# Gating RBAC pelo recurso `cegep.missoes` (apoio_avancado). O escopo por
# org já é feito via active_org. `missao_etiquetas.py` repete estes guardas:
# as etiquetas herdam o mesmo recurso.
ViewMis = Depends(permission_checker('cegep.missoes', 'view'))
CreateMis = Depends(permission_checker('cegep.missoes', 'create'))
DeleteMis = Depends(permission_checker('cegep.missoes', 'delete'))


@router.get(
    '/',
    summary='Listar missões do CEGEP',
    response_model=ApiPaginatedResponse[FragMisSchema],
    dependencies=[ViewMis],
)
async def get_fragmentos(
    session: Session,
    active_org: ActiveOrg,
    params: MissoesFilterParams = Depends(),
):
    """
    Listar missões com filtros avançados e paginação.

    **Segurança:**
    - Todos os parâmetros são validados via Pydantic (MissoesFilterParams)
    - SQLAlchemy ORM usa parameterização automática para prevenir SQL injection
    - Limite máximo de 100 itens por página para prevenir DoS
    - Validação de tipos e limites de tamanho para todos os inputs

    **Filtros disponíveis:**
    - tipo_doc: Tipo do documento
    - n_doc: Número do documento
    - tipo: Tipo da missão
    - user_search: Nome de guerra (busca parcial case-insensitive)
    - city: Nome da cidade (busca parcial case-insensitive)
    - ini/fim: Janela de datas (sobreposição: inclui missões cujo
      intervalo afast-regres intersecta [ini, fim])
    - etiqueta_ids: IDs de etiquetas separados por vírgula
    - internacional: true (só internacionais) ou false (só nacionais)
    - status: regular ou pendente

    **Paginação:**
    - page: Número da página (padrão: 1)
    - per_page: Itens por página (padrão: 20, máx: 100)
    """
    # Pydantic já valida per_page <= 100,
    # mas garantimos via min() por defesa em profundidade
    per_page = min(params.per_page, 100)
    page = max(params.page, 1)  # Redundante, mas mantemos por segurança
    offset = (page - 1) * per_page

    # Conversão de datas com null checks
    # Se ini ou fim não foram fornecidos, usa valores padrão
    # que capturam todas as missões
    if params.ini:
        ini = datetime.combine(params.ini, time(0, 0, 0))
    else:
        # Data mínima que captura todas as missões
        ini = datetime(1900, 1, 1, 0, 0, 0)

    if params.fim:
        fim = datetime.combine(params.fim, time(23, 59, 59))
    else:
        # Data máxima que captura todas as missões
        fim = datetime(2100, 12, 31, 23, 59, 59)

    # Query base com ordenação determinística (afast + id).
    # Filtro de datas por SOBREPOSIÇÃO: inclui toda missão cujo intervalo
    # [afast, regres] intersecta a janela [ini, fim]. Assim missões em
    # andamento ou que cruzam a borda da janela continuam visíveis.
    base_query = (
        select(FragMis)
        .options(selectinload(FragMis.users))
        .filter(
            FragMis.uae == active_org,
            FragMis.afast <= fim,
            FragMis.regres >= ini,
        )
        .order_by(FragMis.afast.desc(), FragMis.id.desc())
    )

    # Query de contagem. Usa COUNT(DISTINCT id) porque os filtros de
    # cidade/militar/etiqueta abaixo adicionam JOINs que multiplicam linhas;
    # sem o distinct o total ficaria inflado e quebraria a paginação.
    count_query = (
        select(func.count(FragMis.id.distinct()))
        .select_from(FragMis)
        .filter(
            FragMis.uae == active_org,
            FragMis.afast <= fim,
            FragMis.regres >= ini,
        )
    )

    # Aplica filtros validados em ambas as queries.
    # tipo_doc e tipo aceitam múltiplos valores separados por vírgula
    # (multi-select do front), portanto usamos IN ao invés de igualdade.
    if params.tipo_doc:
        tipos_doc = [
            t.strip() for t in params.tipo_doc.split(',') if t.strip()
        ]
        if tipos_doc:
            base_query = base_query.where(FragMis.tipo_doc.in_(tipos_doc))
            count_query = count_query.where(FragMis.tipo_doc.in_(tipos_doc))

    if params.n_doc:
        base_query = base_query.where(FragMis.n_doc == params.n_doc)
        count_query = count_query.where(FragMis.n_doc == params.n_doc)

    if params.tipo:
        tipos = [t.strip() for t in params.tipo.split(',') if t.strip()]
        if tipos:
            base_query = base_query.where(FragMis.tipo.in_(tipos))
            count_query = count_query.where(FragMis.tipo.in_(tipos))

    if params.internacional is not None:
        base_query = base_query.where(
            FragMis.internacional == params.internacional
        )
        count_query = count_query.where(
            FragMis.internacional == params.internacional
        )

    if params.status:
        base_query = base_query.where(FragMis.status == params.status)
        count_query = count_query.where(FragMis.status == params.status)

    # Os filtros de cidade/militar/etiqueta adicionam JOINs 1:N que
    # multiplicam as linhas de FragMis. O count já usa DISTINCT; a query
    # de itens também precisa, senão o offset/limit opera sobre linhas
    # duplicadas e as páginas vêm com itens faltando/repetidos.
    tem_join_multiplicador = False

    # Filtro por cidade (busca parcial case-insensitive)
    # SQLAlchemy ORM usa parameterização automática, prevenindo SQL injection
    if params.city:
        tem_join_multiplicador = True
        base_query = (
            base_query
            .join(PernoiteFrag)
            .join(Cidade)
            .where(
                func.unaccent(Cidade.nome).ilike(
                    func.unaccent(f'%{params.city}%')
                )
            )
        )
        count_query = (
            count_query
            .join(PernoiteFrag)
            .join(Cidade)
            .where(
                func.unaccent(Cidade.nome).ilike(
                    func.unaccent(f'%{params.city}%')
                )
            )
        )

    # Filtro por nome de guerra (busca parcial case-insensitive)
    # SQLAlchemy ORM usa parameterização automática, prevenindo SQL injection
    if params.user_search:
        tem_join_multiplicador = True
        base_query = (
            base_query
            .join(UserFrag)
            .join(User)
            .where(
                func.unaccent(User.nome_guerra).ilike(
                    func.unaccent(f'%{params.user_search}%')
                )
            )
        )
        count_query = (
            count_query
            .join(UserFrag)
            .join(User)
            .where(
                func.unaccent(User.nome_guerra).ilike(
                    func.unaccent(f'%{params.user_search}%')
                )
            )
        )

    # Filtro por etiquetas (multi-select)
    if params.etiqueta_ids:
        ids = [
            int(id.strip())
            for id in params.etiqueta_ids.split(',')
            if id.strip().isdigit()
        ]

        if ids:
            tem_join_multiplicador = True
            base_query = base_query.join(
                FragEtiqueta, FragEtiqueta.frag_id == FragMis.id
            ).where(FragEtiqueta.etiqueta_id.in_(ids))

            count_query = count_query.join(
                FragEtiqueta, FragEtiqueta.frag_id == FragMis.id
            ).where(FragEtiqueta.etiqueta_id.in_(ids))

    if tem_join_multiplicador:
        base_query = base_query.distinct()

    # Executa count e fetch
    total = await session.scalar(count_query) or 0
    frags_result = await session.scalars(
        base_query.offset(offset).limit(per_page)
    )
    db_frags = frags_result.unique().all()

    # Ordena os usuários dentro de cada missão por posto/antiguidade
    for frag in db_frags:
        frag.users.sort(key=lambda u: u.user.antiguidade)

    return paginated_response(
        items=db_frags,
        total=total,
        page=page,
        per_page=per_page,
    )


@router.get(
    '/{id}',
    summary='Obter missão do CEGEP com histórico',
    response_model=ApiResponse[MissaoDetail],
    dependencies=[ViewMis],
)
async def get_missao(id: int, session: Session, active_org: ActiveOrg):
    """Obter uma missão específica pelo ID, com histórico de auditoria."""
    missao = await session.scalar(
        select(FragMis)
        .options(selectinload(FragMis.users))
        .where(FragMis.id == id, FragMis.uae == active_org)
    )
    if not missao:
        raise HTTPException(
            status_code=HTTPStatus.NOT_FOUND,
            detail='Missão não encontrada',
        )

    # Ordena usuários por posto/antiguidade
    missao.users.sort(key=lambda u: u.user.antiguidade)

    # Buscar logs de auditoria
    logs_result = await session.scalars(
        select(UserActionLog)
        .options(selectinload(UserActionLog.user))
        .where(
            UserActionLog.resource == RESOURCE,
            UserActionLog.resource_id == id,
        )
        .order_by(UserActionLog.timestamp.desc(), UserActionLog.id.desc())
        .limit(100)
    )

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
            MissaoLogOut(
                id=log.id,
                user=UserPublic.model_validate(log.user),
                action=log.action,
                before=before,
                after=after,
                timestamp=log.timestamp,
            )
        )

    # Valida passando pelo `FragMisSchema`: direto do ORM, o campo `custos`
    # do detalhe leria o JSONB bruto de `FragMis.custos`.
    missao_detail = MissaoDetail.model_validate(
        FragMisSchema.model_validate(missao), from_attributes=True
    )
    missao_detail.logs = logs
    # Avaliação ao abrir a missão: compara o hash dos inputs atuais com o
    # gravado no cache de custos (detecta drift) e a versão da fórmula.
    congelada = missao.id in await missoes_congeladas([missao.id], session)
    avaliacao = await avaliar_missao(missao, session, congelada=congelada)
    missao_detail.custo_inconsistente = avaliacao.situacao != 'ok'
    missao_detail.situacao_custo = avaliacao.situacao
    # Resumo do custo gravado, só leitura (nunca levanta).
    missao_detail.custos = resumo_custos_missao(
        avaliacao,
        missao_detail.users,
        missao_detail.pernoites,
        congelada=congelada,
        missao_id=missao.id,
    )

    return success_response(data=missao_detail)


@router.post(
    '/postos',
    summary='Consultar posto e pendências dos militares no período da missão',
    response_model=ApiResponse[list[PostoMissaoOut]],
    dependencies=[CreateMis],
)
async def consultar_postos_missao(
    payload: PostosMissaoInput, session: Session, active_org: ActiveOrg
):
    """Posto que cada militar terá na missão e o que impede o lançamento
    dele, sem gravar nada.

    As pendências são outras missões no período, inclusive de outra
    organização, e a falta de comissionamento para situação `c`. O posto vem do
    histórico de promoções, na data do afastamento, e é o mesmo que a
    gravação da missão aplica. Use antes de salvar: `bloqueia` indica que a
    gravação recusaria o militar neste período, e o motivo está em `aviso`,
    em `pendencias` ou nos dois.

    Exige `cegep.missoes.create`. Só responde sobre militar da organização
    ativa ou que já esteja na missão informada; os demais voltam bloqueados,
    sem posto.
    """
    return success_response(
        data=await consultar_militares(payload, session, active_org)
    )


@router.post(
    '/',
    summary='Criar ou atualizar missão do CEGEP',
    response_model=ApiResponse[None],
    dependencies=[CreateMis],
    responses={
        HTTPStatus.BAD_REQUEST: {
            'model': ApiErrorResponse,
            'description': (
                'Regra da missão não atendida: período ou pernoites, '
                'promoção de militar durante a missão, militar sem promoção '
                'registrada até o afastamento, conflito com outra missão ou '
                'com comissionamento, ou falta de valor vigente de diária ou '
                'soldo.'
            ),
        },
        HTTPStatus.NOT_FOUND: {
            'model': ApiErrorResponse,
            'description': 'Missão inexistente na organização ativa.',
        },
        HTTPStatus.CONFLICT: {
            'model': ApiErrorResponse,
            'description': 'Missão ligada a comissionamento fechado.',
        },
    },
)
async def create_or_update_missao(
    payload: FragMisSchema,
    session: Session,
    current_user: CurrentUser,
    active_org: ActiveOrg,
):
    """Cria a missão ou, com `id`, substitui a existente na organização ativa.

    Exige `cegep.missoes.create`. Pernoites, militares e etiquetas são
    trocados pelos enviados, e os custos da missão e dos comissionamentos
    ligados são recalculados. O `p_g` enviado é ignorado: o posto vem do
    histórico de promoções (consulte `POST /cegep/missoes/postos`).
    """
    # Edição sem o campo (cliente antigo) mantém o valor gravado, então é ele
    # que decide se o encadeamento de missão nacional se aplica.
    internacional = payload.internacional
    if payload.id and 'internacional' not in payload.model_fields_set:
        internacional = bool(
            await session.scalar(
                select(FragMis.internacional).where(
                    FragMis.id == payload.id, FragMis.uae == active_org
                )
            )
        )

    # Regras estruturais (datas, pernoites na janela, militares repetidos)
    # antes de tocar no banco — 400 rico em vez de 500 no cálculo de custos.
    validar_regras_missao(payload, internacional=internacional)

    await bloquear_missoes([payload.id] if payload.id else [], session)

    # Capturar snapshot anterior e usuários antigos ANTES de deletar
    usuarios_antigos_comiss: list[tuple[int, date, date]] = []
    ids_antigos: list[int] = []
    postos_gravados: dict[int, PostoGradEnum] = {}
    before_snapshot: dict | None = None
    missao_antiga: FragMis | None = None
    if payload.id:
        missao_antiga = await session.scalar(
            select(FragMis)
            .options(selectinload(FragMis.users))
            .where(FragMis.id == payload.id, FragMis.uae == active_org)
            .execution_options(populate_existing=True)
        )
        if missao_antiga:
            # Missão de comissionamento fechado está congelada.
            await exigir_missao_descongelada(missao_antiga.id, session)
            ids_antigos = [u.user_id for u in missao_antiga.users]
            postos_gravados = {
                u.user_id: PostoGradEnum(u.p_g) for u in missao_antiga.users
            }
            before_snapshot = missao_snapshot(
                missao_antiga,
                missao_antiga.users,
                missao_antiga.pernoites,
                missao_antiga.etiquetas,
            )
            usuarios_antigos_comiss = [
                (
                    u.user_id,
                    missao_antiga.afast.date(),
                    missao_antiga.regres.date(),
                )
                for u in missao_antiga.users
                if u.sit == 'c'
            ]

    # Militares (CC-3): serializa gravações que se sobreponham no mesmo
    # militar, de qualquer organização. Ordem: referências, missões,
    # militares, comissionamentos.
    await bloquear_militares(
        {*ids_antigos, *(u.user_id for u in payload.users)}, session
    )

    # Comissão antes de qualquer UPDATE/DELETE da missão: fechamento segue
    # a mesma ordem e pode ler as missões enquanto aguardamos este lock.
    footprints = [
        (uid, active_org, afast, regres)
        for uid, afast, regres in usuarios_antigos_comiss
    ]
    footprints.extend(
        (u.user_id, active_org, payload.afast.date(), payload.regres.date())
        for u in payload.users
        if u.sit == 'c'
    )
    comiss_ids = await localizar_comiss_por_footprints(footprints, session)
    await bloquear_comissionamentos(comiss_ids, session)
    comiss_travados = set(comiss_ids)

    # Um fechamento concorrente pode ter confirmado enquanto esperávamos o
    # lock: relê o congelamento agora que as comissões estão travadas.
    # Só para missão da org ativa: id de outra org segue para o 404.
    if missao_antiga:
        await exigir_missao_descongelada(missao_antiga.id, session)

    missao = await adicionar_missao(payload, session, active_org)

    # O posto determina o valor pago: vem do histórico, não do cliente.
    await aplicar_postos(payload, postos_gravados, session, active_org)

    await verificar_conflitos(payload, session, active_org)

    await verificar_usrs_comiss(
        [u for u in payload.users if u.sit == 'c'],
        payload.afast,
        payload.regres,
        session,
        active_org,
    )

    # Adiciona pernoites (flush para obter os IDs usados no cálculo)
    pernoites: list[PernoiteFrag] = []
    for p in payload.pernoites:
        pnt_data = PernoiteFragMis.model_validate(p).model_dump(
            exclude={'cidade', 'id', 'frag_id'}
        )
        pernoite = PernoiteFrag(**pnt_data, frag_id=missao.id)
        session.add(pernoite)
        await session.flush()
        pernoites.append(pernoite)

    # Adiciona militares
    users_frag: list[UserFrag] = []
    for u in payload.users:
        user_data = UserFragMis.model_validate(u).model_dump(
            exclude={'user', 'id', 'frag_id'}
        )
        user_frag = UserFrag(**user_data, frag_id=missao.id)
        session.add(user_frag)
        users_frag.append(user_frag)

    # Ponto único de invalidação: recalcula o cache de custos da missão e
    # dos comissionamentos afetados (situação nova + footprints antigos).
    await sincronizar_custos_missao(
        missao,
        users_frag,
        pernoites,
        session,
        active_org,
        comiss_travados=comiss_travados,
        user_id=current_user.id,
        footprints_antigos=tuple(usuarios_antigos_comiss),
    )

    # Log de auditoria. O after-snapshot usa os dados aninhados do próprio
    # payload (já validados) em vez dos objetos ORM recém-criados: estes
    # não têm `user`/`cidade` carregados e acessá-los dispararia lazy-load
    # fora do greenlet.
    after_snapshot = missao_snapshot(
        missao, payload.users, payload.pernoites, payload.etiquetas
    )
    if not payload.id or before_snapshot != after_snapshot:
        await log_user_action(
            session=session,
            user_id=current_user.id,
            action='update' if payload.id else 'create',
            resource=RESOURCE,
            resource_id=missao.id,
            before=before_snapshot,
            after=after_snapshot,
        )

    await session.commit()

    return success_response(message='Missão salva com sucesso')


@router.delete(
    '/{id}',
    summary='Excluir missão do CEGEP',
    response_model=ApiResponse[None],
    dependencies=[DeleteMis],
)
async def delete_fragmis(
    id: int,
    session: Session,
    current_user: CurrentUser,
    active_org: ActiveOrg,
):
    await bloquear_missoes([id], session)
    db_frag = await session.scalar(
        select(FragMis)
        .options(selectinload(FragMis.users))
        .where(FragMis.id == id, FragMis.uae == active_org)
        .execution_options(populate_existing=True)
    )
    if not db_frag:
        raise HTTPException(
            status_code=HTTPStatus.NOT_FOUND,
            detail='Missão não encontrada',
        )

    # Missão de comissionamento fechado está congelada.
    await exigir_missao_descongelada(id, session)

    # Guardar dados antes de deletar para recalcular comissionamentos
    comiss_users = [
        (u.user_id, db_frag.afast.date(), db_frag.regres.date())
        for u in db_frag.users
        if u.sit == 'c'
    ]

    comiss_ids = await localizar_comiss_por_footprints(
        [
            (uid, active_org, afast, regres)
            for uid, afast, regres in comiss_users
        ],
        session,
    )
    await bloquear_comissionamentos(comiss_ids, session)

    # Um fechamento concorrente pode ter confirmado enquanto esperávamos o
    # lock: relê o congelamento agora que as comissões estão travadas.
    await exigir_missao_descongelada(id, session)

    # Snapshot rico para auditoria antes de remover (users/pernoites/
    # etiquetas já vêm carregados via selectinload/lazy='selectin')
    before_snapshot = missao_snapshot(
        db_frag, db_frag.users, db_frag.pernoites, db_frag.etiquetas
    )

    await registrar_historico(
        session, id, db_frag.custos, {}, 'edicao', current_user.id
    )

    await session.execute(
        delete(PernoiteFrag).where(PernoiteFrag.frag_id == id)
    )
    await session.execute(delete(UserFrag).where(UserFrag.frag_id == id))

    await session.delete(db_frag)

    # Registra a exclusão. Os logs anteriores da missão são preservados
    # para manter a trilha de auditoria mesmo após a remoção.
    await log_user_action(
        session=session,
        user_id=current_user.id,
        action='delete',
        resource=RESOURCE,
        resource_id=id,
        before=before_snapshot,
        after=None,
    )

    # Recalcular cache dos comissionamentos afetados após deletar
    # Só os abertos: o fechado nunca é tocado (defesa em profundidade).
    abertos = await session.scalars(
        select(Comissionamento.id)
        .where(
            Comissionamento.id.in_(comiss_ids),
            Comissionamento.status == 'aberto',
        )
        .order_by(Comissionamento.id)
    )
    for comiss_id in abertos.all():
        await recalcular_cache_comiss(comiss_id, session)

    await session.commit()

    return success_response(message='Missão removida com sucesso')
