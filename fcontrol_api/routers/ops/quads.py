from collections import defaultdict
from datetime import date
from http import HTTPStatus
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import delete, func
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.future import select
from sqlalchemy.orm import selectinload

from fcontrol_api.database import get_session
from fcontrol_api.enums.notificacao import NotifTipo
from fcontrol_api.models.shared.funcoes import FuncaoUae
from fcontrol_api.models.shared.posto_grad import PostoGrad
from fcontrol_api.models.shared.quads import (
    Quad,
    QuadsFunc,
    QuadsGroup,
    QuadsType,
)
from fcontrol_api.models.shared.tripulantes import Tripulante
from fcontrol_api.models.shared.users import User
from fcontrol_api.schemas.ops.quads import (
    QuadBatchDelete,
    QuadOrfaoTripInfo,
    QuadPublic,
    QuadSchema,
    QuadsEqualizacao,
    QuadsEqualizacaoDelete,
    QuadsEqualizacaoItem,
    QuadsGroupCreate,
    QuadsGroupOut,
    QuadsGroupSchema,
    QuadsGroupUpdate,
    QuadsOrfaoEntry,
    QuadsOrfaosDelete,
    QuadsOrfaosDeleteResponse,
    QuadsTypeCreate,
    QuadsTypeOut,
    QuadsTypeUpdate,
    QuadUpdate,
    TripQuadEntry,
    TripQuadInfo,
)
from fcontrol_api.schemas.response import ApiResponse
from fcontrol_api.security import ActiveOrg, permission_checker
from fcontrol_api.services.quads import notificar_quadro, rotulos_de_tipos
from fcontrol_api.utils.responses import success_response

Session = Annotated[AsyncSession, Depends(get_session)]

router = APIRouter(prefix='/quads', tags=['quads'])

ManageQuads = Depends(permission_checker('ops.quadrinhos', 'create'))
UpdateQuads = Depends(permission_checker('ops.quadrinhos', 'update'))
DeleteQuads = Depends(permission_checker('ops.quadrinhos', 'delete'))

# Equalização: quem tem menos fica com EQUALIZAR_MANTER, e só se sugere a
# partir de EQUALIZAR_MINIMO, para não voltar a cada lançamento.
EQUALIZAR_MANTER = 5
EQUALIZAR_MINIMO = 10

# Datas repetidas citadas na recusa de um lançamento, para caber no aviso.
MAX_DATAS_AVISO = 5


def _concorrentes(active_org: str, funcao: str) -> list:
    """Quem aparece no quadro. A equalização conta os mesmos."""
    return [
        Tripulante.uae == active_org,
        Tripulante.active,
        Tripulante.func == funcao,
        Tripulante.oper != 'al',
        Tripulante.data_op.is_not(None),
    ]


@router.post(
    '/',
    summary='Lançar quadrinhos para tripulantes, em lote',
    status_code=HTTPStatus.CREATED,
    response_model=ApiResponse[None],
)
async def create_quad(
    quads: list[QuadSchema],
    session: Session,
    active_org: ActiveOrg,
    user: Annotated[User, ManageQuads],
):
    # Escopo multi-tenant: todo trip_id do lote deve ser de tripulante da
    # org ativa — bloqueia gravar quadrinho em tripulante de outra unidade.
    # A MESMA query já traz `user_id` e `func` de cada tripulante para a
    # emissão da notificação adiante (evita select extra e, principalmente,
    # evita ler atributo lazy de ORM fora do greenlet).
    trip_ids = {quad.trip_id for quad in quads}
    rows = (
        await session.execute(
            select(Tripulante.id, Tripulante.user_id, Tripulante.func).where(
                Tripulante.id.in_(trip_ids),
                Tripulante.uae == active_org,
            )
        )
    ).all()
    trip_info = {tid: (uid, tfunc) for tid, uid, tfunc in rows}
    validos = set(trip_info)
    if trip_ids - validos:
        raise HTTPException(
            status_code=HTTPStatus.NOT_FOUND,
            detail='Tripulante não encontrado',
        )

    # Mesmo escopo para o TIPO: `quads_type` pende de um `quads_group`, que
    # é da org (a amarra vive em `rotulos_de_tipos`). A MESMA consulta
    # devolve o `long` usado no payload da notificação adiante.
    type_ids = {quad.type_id for quad in quads}
    tipos_rotulo = await rotulos_de_tipos(session, type_ids, active_org)
    if type_ids - set(tipos_rotulo):
        raise HTTPException(
            status_code=HTTPStatus.NOT_FOUND,
            detail='Tipo de quadrinho não encontrado',
        )

    # Tudo ou nada: a recusa diz quais datas já existem.
    pedidos = {
        (quad.trip_id, quad.type_id, quad.value)
        for quad in quads
        if quad.value
    }
    existentes = await session.execute(
        select(Quad.trip_id, Quad.type_id, Quad.value).where(
            Quad.trip_id.in_(trip_ids),
            Quad.type_id.in_(type_ids),
            Quad.value.in_({value for *_, value in pedidos}),
        )
    )
    repetidas = sorted({
        row.value for row in existentes if tuple(row) in pedidos
    })
    if repetidas:
        datas = ', '.join(f'{d:%d/%m/%Y}' for d in repetidas[:MAX_DATAS_AVISO])
        if len(repetidas) > MAX_DATAS_AVISO:
            datas += f' e mais {len(repetidas) - MAX_DATAS_AVISO}'
        raise HTTPException(
            status_code=HTTPStatus.BAD_REQUEST,
            detail=(
                f'Quadrinho já registrado em {datas}. Nada foi adicionado.'
            ),
        )

    insert_quads = [
        Quad(
            value=quad.value,
            description=quad.description,
            type_id=quad.type_id,
            trip_id=quad.trip_id,
        )
        for quad in quads
    ]
    session.add_all(insert_quads)

    # Notifica o tripulante no PORTAL (audiencia 'tripulante': quadrinho é
    # dado do FatBird, invisível no sino do client).
    #
    # Agrupado por (tripulante, TIPO), não só por tripulante: a tela lança
    # um tipo por vez para um tripulante — variando só a quantidade
    # (lastros ou intervalo de datas) —, mas o endpoint aceita lote
    # arbitrário. Agrupar pelo par mantém "uma notificação = um tipo"
    # verdadeiro por construção; sem isso um lote misto viraria um item só
    # com o deep-link apontando para um dos tipos, escolhido por acaso.
    quads_por_alvo: dict[tuple[int, int], list[QuadSchema]] = defaultdict(list)
    for quad in quads:
        quads_por_alvo[(quad.trip_id, quad.type_id)].append(quad)

    for (trip_id, type_id), itens in quads_por_alvo.items():
        # Só dados já em memória (payload validado + rows das queries de
        # validação) — nenhum atributo lazy de ORM, para não disparar
        # select assíncrono fora do greenlet.
        alvo_user_id, alvo_func = trip_info[trip_id]
        nome_tipo, nome_grupo = tipos_rotulo[type_id]
        qtd = len(itens)
        await notificar_quadro(
            session,
            alvo_user_id=alvo_user_id,
            active_org=active_org,
            tipo=NotifTipo.QUADRO_RECEBIDO,
            titulo=f'Você recebeu {qtd} quadrinho(s)',
            type_id=type_id,
            nome_tipo=nome_tipo,
            nome_grupo=nome_grupo,
            func=alvo_func,
            qtd=qtd,
            created_by=user.id,
        )

    # Commit ÚNICO para quadrinhos + notificações: rollback da mutação
    # leva a notificação junto (contrato de `services/notificacoes.py`).
    await session.commit()

    return success_response(message='Quadrinho inserido com sucesso')


@router.get(
    '/trip/{trip_id}',
    summary='Listar quadrinhos de um tripulante por tipo',
    status_code=HTTPStatus.OK,
    response_model=ApiResponse[list[QuadPublic]],
)
async def quads_by_trip(
    trip_id: int,
    type_id: int,
    session: Session,
    active_org: ActiveOrg,
):
    # Escopo por org: sem o join em Tripulante, qualquer autenticado lia o
    # quadrinho de tripulante de outra unidade só chutando o trip_id.
    query = (
        select(Quad)
        .join(Tripulante, Tripulante.id == Quad.trip_id)
        .where(
            (Quad.trip_id == trip_id)
            & (Quad.type_id == type_id)
            & (Tripulante.uae == active_org)
        )
        .order_by(
            Quad.value.desc().nulls_last()
        )  # valores em DESC, NULLs por último
    )

    result = await session.scalars(query)
    quads = result.all()

    return success_response(data=[QuadPublic.model_validate(q) for q in quads])


@router.get(
    '/',
    summary='Listar quadrinhos dos tripulantes de uma função',
    status_code=HTTPStatus.OK,
    response_model=ApiResponse[list[TripQuadEntry]],
)
async def list_quads(
    session: Session,
    active_org: ActiveOrg,
    tipo_quad: int = 1,  # sobr preto
    funcao: str = 'mc',
    proj: str | None = None,
):
    # 1. CTE para obter os IDs dos tripulantes que correspondem aos filtros
    trip_filters = _concorrentes(active_org, funcao)

    # Sem `proj`, o quadro considera todos os projetos operados pela org.
    # Sem distinguir caixa: o modelo passou a `KC-390` por SQL avulso e a
    # migration de tenantização ainda semeia `kc-390` (ver `dominio.md`).
    if proj:
        trip_filters.append(func.upper(Tripulante.proj) == proj.upper())

    trip_ids_cte = (
        select(Tripulante.id).where(*trip_filters).cte('trip_ids_cte')
    )

    # 2. CTE para contar o total de quadrinhos de cada tripulante
    quad_counts_cte = (
        select(Quad.trip_id, func.count(Quad.id).label('total_quads'))
        .where(
            Quad.trip_id.in_(select(trip_ids_cte.c.id)),
            Quad.type_id == tipo_quad,
        )
        .group_by(Quad.trip_id)
        .cte('quad_counts_cte')
    )

    # 3. Query principal para buscar os tripulantes e a contagem total
    # Faz um LEFT JOIN com a contagem, para incluir tripulantes sem quadrinhos
    trip_query = (
        select(Tripulante, quad_counts_cte.c.total_quads)
        .outerjoin(quad_counts_cte, Tripulante.id == quad_counts_cte.c.trip_id)
        .options(
            selectinload(Tripulante.user).selectinload(User.posto),
        )
        .where(Tripulante.id.in_(select(trip_ids_cte.c.id)))
        .order_by(Tripulante.data_op, Tripulante.id)
    )

    trips_result = await session.execute(trip_query)
    trip_data = (
        trips_result.unique().all()
    )  # Retorna tuplas (Tripulante, total_quads)

    if not trip_data:
        return success_response(data=[])

    # Extrai os IDs e o min_length dos resultados
    trip_ids = [trip.id for trip, _ in trip_data]
    min_length = min(
        (total_quads if total_quads is not None else 0)
        for _, total_quads in trip_data
    )

    # 4. Query avançada para buscar APENAS os quadrinhos já fatiados
    n_slice = 0 if min_length == 0 else min_length - 1

    # CTE para rankear os quadrinhos
    ranked_quads_cte = (
        select(
            Quad,
            func
            .row_number()
            .over(
                partition_by=Quad.trip_id,
                order_by=Quad.value.asc().nullsfirst(),
            )
            .label('rn'),
        )
        .where(Quad.trip_id.in_(trip_ids), Quad.type_id == tipo_quad)
        .cte('ranked_quads')
    )

    # Query final para buscar os quadrinhos já fatiados
    final_quads_query = select(ranked_quads_cte).where(
        ranked_quads_cte.c.rn > n_slice
    )

    quads_result = await session.execute(final_quads_query)
    all_quads_data = quads_result.mappings()

    # 5. Agrupa os dicionários de dados por trip_id
    quads_by_trip_id = defaultdict(list)
    for q_data in all_quads_data:
        quads_by_trip_id[q_data['trip_id']].append(q_data)

    # 6. Monta a resposta final
    response = []
    for trip, total_quads in trip_data:
        trip_info = TripQuadInfo.model_validate(trip)

        response.append(
            TripQuadEntry(
                trip=trip_info,
                quads=[
                    QuadPublic.model_validate(q)
                    for q in quads_by_trip_id[trip.id]
                ],
                quads_len=total_quads if total_quads is not None else 0,
            )
        )

    return success_response(data=response)


@router.get(
    '/orfaos',
    summary='Listar tripulantes inativos com quadrinhos',
    status_code=HTTPStatus.OK,
    response_model=ApiResponse[list[QuadsOrfaoEntry]],
    dependencies=[DeleteQuads],
)
async def list_orphan_quads(
    session: Session, active_org: ActiveOrg, funcao: str, tipo_quad: int
):
    query = (
        select(Tripulante, func.count(Quad.id).label('quads_count'))
        .join(Quad, Quad.trip_id == Tripulante.id)
        .join(User, User.id == Tripulante.user_id)
        .join(PostoGrad, PostoGrad.short == User.p_g)
        .where(
            Tripulante.uae == active_org,
            Tripulante.active.is_(False),
            Tripulante.func == funcao,
            Quad.type_id == tipo_quad,
        )
        .group_by(Tripulante.id, User.id, PostoGrad.ant)
        .options(selectinload(Tripulante.user).selectinload(User.posto))
        .order_by(
            PostoGrad.ant.asc(),
            User.ult_promo.asc().nulls_first(),
            func.coalesce(User.ant_rel, 0).asc(),
            Tripulante.id,
        )
    )

    result = await session.execute(query)
    rows = result.all()

    response = [
        QuadsOrfaoEntry(
            trip=QuadOrfaoTripInfo.model_validate(trip),
            quads_count=quads_count,
        )
        for trip, quads_count in rows
    ]

    return success_response(data=response)


@router.delete(
    '/orfaos',
    summary='Excluir quadrinhos de tripulantes inativos',
    response_model=ApiResponse[QuadsOrfaosDeleteResponse],
    dependencies=[DeleteQuads],
)
async def delete_orphan_quads(
    payload: QuadsOrfaosDelete, session: Session, active_org: ActiveOrg
):
    valid_ids_q = select(Tripulante.id).where(
        Tripulante.id.in_(payload.trip_ids),
        Tripulante.uae == active_org,
        Tripulante.active.is_(False),
    )
    valid_ids = (await session.execute(valid_ids_q)).scalars().all()

    deleted = 0
    if valid_ids:
        result = await session.execute(
            delete(Quad).where(
                Quad.trip_id.in_(valid_ids),
                Quad.type_id == payload.tipo_quad,
            )
        )
        await session.commit()
        deleted = result.rowcount

    return success_response(
        data=QuadsOrfaosDeleteResponse(deleted=deleted, trips=len(valid_ids)),
        message=(
            f'{deleted} quadrinho(s) de {len(valid_ids)} '
            f'tripulante(s) removido(s)'
        ),
    )


async def _equalizacao(
    session: AsyncSession,
    active_org: str,
    funcao: str,
    tipo_quad: int,
    *,
    travar: bool = False,
) -> QuadsEqualizacao:
    """Quadrinhos em comum que podem sair, a mesma quantidade de cada um."""
    trips = (
        await session.scalars(
            select(Tripulante)
            .options(selectinload(Tripulante.user).selectinload(User.posto))
            .where(*_concorrentes(active_org, funcao))
            .order_by(Tripulante.data_op, Tripulante.id)
        )
    ).all()

    query = (
        select(Quad.id, Quad.trip_id, Quad.value)
        .where(
            Quad.trip_id.in_([trip.id for trip in trips]),
            Quad.type_id == tipo_quad,
        )
        .order_by(Quad.id)
    )
    if travar:
        query = query.with_for_update()

    # Lastros primeiro, depois as datas mais antigas: a ordem em que saem.
    # Em Python porque o banco ordena antes de esperar a trava, e a data
    # pode mudar nessa espera.
    quads_do_tipo = sorted(
        await session.execute(query),
        key=lambda quad: (quad.value or date.min, quad.id),
    )
    por_trip = defaultdict(list)
    for quad in quads_do_tipo:
        por_trip[quad.trip_id].append(quad)

    minimo = min((len(por_trip[trip.id]) for trip in trips), default=0)
    if minimo < EQUALIZAR_MINIMO:
        return QuadsEqualizacao(por_tripulante=0, ids=[], itens=[])

    n = minimo - EQUALIZAR_MANTER
    ids, itens = [], []
    for trip in trips:
        quads = por_trip[trip.id]
        ids += [quad.id for quad in quads[:n]]
        datas = [quad.value for quad in quads[:n] if quad.value]
        itens.append(
            QuadsEqualizacaoItem(
                trip=TripQuadInfo.model_validate(trip),
                total=len(quads),
                lastros=n - len(datas),
                datas=len(datas),
                ate=datas[-1] if datas else None,
            )
        )
    return QuadsEqualizacao(por_tripulante=n, ids=ids, itens=itens)


@router.get(
    '/equalizacao',
    summary='Calcular quadrinhos excedentes em comum, sem excluir',
    response_model=ApiResponse[QuadsEqualizacao],
    dependencies=[DeleteQuads],
)
async def get_equalizacao(
    session: Session, active_org: ActiveOrg, funcao: str, tipo_quad: int
):
    return success_response(
        data=await _equalizacao(session, active_org, funcao, tipo_quad)
    )


@router.delete(
    '/equalizacao',
    summary='Excluir quadrinhos excedentes em comum (equalizar)',
    response_model=ApiResponse[None],
    dependencies=[DeleteQuads],
)
async def equalizar_quads(
    body: QuadsEqualizacaoDelete, session: Session, active_org: ActiveOrg
):
    """Apaga a sobra em comum. Não notifica o tripulante, por decisão."""
    atual = await _equalizacao(
        session, active_org, body.funcao, body.tipo_quad, travar=True
    )
    # Alguém lançou ou apagou depois que a janela abriu: o que o usuário
    # conferiu já não é o que sairia.
    if set(atual.ids) != set(body.ids):
        raise HTTPException(
            status_code=HTTPStatus.CONFLICT,
            detail=(
                'Os quadrinhos mudaram desde que a janela abriu. '
                'Nada foi apagado: confira os números novos.'
            ),
        )

    await session.execute(delete(Quad).where(Quad.id.in_(atual.ids)))
    await session.commit()

    return success_response(
        message=(
            f'{len(atual.ids)} quadrinho(s) removido(s), '
            f'{atual.por_tripulante} de cada tripulante'
        )
    )


@router.delete(
    '/', summary='Excluir quadrinhos em lote', response_model=ApiResponse[None]
)
async def delete_quads(
    body: QuadBatchDelete,
    session: Session,
    active_org: ActiveOrg,
    user: Annotated[User, DeleteQuads],
):
    # Lê ANTES de apagar: é a única janela para saber a quem a remoção
    # interessa (o quad guarda `trip_id`, mas a notificação vai para o
    # `user_id`) e qual tipo saiu. O escopo de org é o mesmo de antes —
    # id de outra unidade não entra na lista e, portanto, não é apagado.
    alvos = (
        await session.execute(
            select(
                Quad.id,
                Quad.type_id,
                Quad.trip_id,
                Tripulante.user_id,
                Tripulante.func,
            )
            .join(Tripulante, Tripulante.id == Quad.trip_id)
            .where(Quad.id.in_(body.ids), Tripulante.uae == active_org)
        )
    ).all()

    if not alvos:
        raise HTTPException(
            status_code=HTTPStatus.NOT_FOUND,
            detail='Nenhum quadrinho encontrado',
        )

    await session.execute(
        delete(Quad).where(Quad.id.in_([row.id for row in alvos]))
    )

    # Rótulo dos tipos removidos, no mesmo escopo de org do lançamento.
    tipos_rotulo = await rotulos_de_tipos(
        session, {row.type_id for row in alvos}, active_org
    )

    # Mesmo agrupamento do lançamento — (tripulante, tipo) —, para o item
    # do sino dizer QUAL quadrinho saiu e levar ao lugar certo.
    removidos: dict[tuple[int, int], int] = defaultdict(int)
    info_alvo: dict[int, tuple[int, str]] = {}
    for row in alvos:
        removidos[(row.trip_id, row.type_id)] += 1
        info_alvo[row.trip_id] = (row.user_id, row.func)

    for (trip_id, type_id), qtd in removidos.items():
        nome_tipo, nome_grupo = tipos_rotulo[type_id]
        alvo_user_id, alvo_func = info_alvo[trip_id]
        await notificar_quadro(
            session,
            alvo_user_id=alvo_user_id,
            active_org=active_org,
            tipo=NotifTipo.QUADRO_REMOVIDO,
            titulo=f'Foram removidos {qtd} quadrinho(s)',
            type_id=type_id,
            nome_tipo=nome_tipo,
            nome_grupo=nome_grupo,
            func=alvo_func,
            qtd=qtd,
            created_by=user.id,
        )

    # Commit ÚNICO: se a remoção falhar, o aviso não sobrevive sozinho.
    await session.commit()

    return success_response(message=f'{len(alvos)} quadrinho(s) deletado(s)')


@router.put(
    '/{id}', summary='Atualizar quadrinho', response_model=ApiResponse[None]
)
async def update_quad(
    id: int,
    quad: QuadUpdate,
    session: Session,
    active_org: ActiveOrg,
    _: Annotated[User, UpdateQuads],
):
    # Escopo: o quadrinho deve pertencer a tripulante da org ativa.
    db_quad = await session.scalar(
        select(Quad)
        .join(Tripulante, Tripulante.id == Quad.trip_id)
        .where(Quad.id == id, Tripulante.uae == active_org)
    )

    if not db_quad:
        raise HTTPException(
            status_code=HTTPStatus.NOT_FOUND,
            detail='Quadrinho não encontrado',
        )

    # Remanejar para outro tripulante só dentro da própria org.
    trip_ok = await session.scalar(
        select(Tripulante.id).where(
            Tripulante.id == quad.trip_id,
            Tripulante.uae == active_org,
        )
    )
    if not trip_ok:
        raise HTTPException(
            status_code=HTTPStatus.NOT_FOUND,
            detail='Tripulante não encontrado',
        )

    ss_quad = await session.scalar(
        select(Quad).where(
            (Quad.value == quad.value)
            & (Quad.type_id == db_quad.type_id)
            & (Quad.trip_id == quad.trip_id)
            & (Quad.id != id)
        )
    )

    if ss_quad:
        raise HTTPException(
            status_code=HTTPStatus.BAD_REQUEST,
            detail='Quadrinho já registrado',
        )

    for key, value in quad.model_dump(exclude_unset=True).items():
        if getattr(db_quad, key) != value:
            setattr(db_quad, key, value)

    await session.commit()

    return success_response(message='Quadrinho atualizado')


@router.get(
    '/types',
    summary='Listar grupos de quadrinhos com seus tipos',
    response_model=ApiResponse[list[QuadsGroupSchema]],
)
async def get_quads_type(session: Session, active_org: ActiveOrg):
    result = await session.scalars(
        select(QuadsGroup)
        .where(QuadsGroup.uae == active_org)
        .options(selectinload(QuadsGroup.types).selectinload(QuadsType.funcs))
    )
    groups = result.all()

    for group in groups:
        group.types = sorted(group.types, key=lambda x: x.id)

        for type_quad in group.types:
            # Dedup defensivo: dados legados podem ter linhas duplicadas em
            # quads_func (mesmo type_id + func). dict.fromkeys preserva ordem.
            funcs = list(dict.fromkeys(e.func for e in type_quad.funcs))
            setattr(type_quad, 'funcs_list', funcs)

    return success_response(data=list(groups))


# ===========================================================================
# Gerenciamento da estrutura de quadrinhos (Group -> Type -> Func)
#
# Escopo: usuário com permissão `ops.quadrinhos.create`, restrito à organização
# ativa (QuadsGroup.uae). Deleções bloqueiam quando há dependências (409),
# sem cascade. A associação de funções é declarativa (substitui o conjunto).
# ===========================================================================


async def _get_group_scoped(
    group_id: int, session: AsyncSession, active_org: str
) -> QuadsGroup:
    group = await session.get(QuadsGroup, group_id)
    if not group or group.uae != active_org:
        raise HTTPException(
            status_code=HTTPStatus.NOT_FOUND,
            detail='Grupo de quadrinhos não encontrado',
        )
    return group


async def _get_type_scoped(
    type_id: int, session: AsyncSession, active_org: str
) -> QuadsType:
    type_db = await session.scalar(
        select(QuadsType)
        .join(QuadsGroup, QuadsType.group_id == QuadsGroup.id)
        .where(QuadsType.id == type_id, QuadsGroup.uae == active_org)
    )
    if not type_db:
        raise HTTPException(
            status_code=HTTPStatus.NOT_FOUND,
            detail='Tipo de quadrinho não encontrado',
        )
    return type_db


async def _funcs_validas(
    funcs: list[str], session: AsyncSession, active_org: str
) -> list[str]:
    """Sem repetição e na ordem recebida. Só concorre ao quadrinho função que
    a unidade opera (funcoes_uae)."""
    funcs = list(dict.fromkeys(f.lower() for f in funcs))
    operadas = set(
        await session.scalars(
            select(FuncaoUae.func_cod).where(
                FuncaoUae.uae == active_org,
                FuncaoUae.func_cod.in_(funcs),
                FuncaoUae.active.is_(True),
            )
        )
    )
    if invalidas := [f for f in funcs if f not in operadas]:
        raise HTTPException(
            status_code=HTTPStatus.BAD_REQUEST,
            detail=(
                f'Função não operada pela organização: {", ".join(invalidas)}'
            ),
        )
    return funcs


async def _type_funcs(type_id: int, session: AsyncSession) -> list[str]:
    rows = await session.scalars(
        select(QuadsFunc.func).where(QuadsFunc.type_id == type_id)
    )
    return list(rows)


def _type_out(type_db: QuadsType, funcs_list: list[str]) -> QuadsTypeOut:
    # funcs_list não é atributo do model (QuadsType expõe a relationship
    # `funcs`), por isso o Out é montado explicitamente.
    return QuadsTypeOut(
        id=type_db.id,
        group_id=type_db.group_id,
        short=type_db.short,
        long=type_db.long,
        funcs_list=funcs_list,
    )


@router.post(
    '/groups',
    summary='Criar grupo de quadrinhos',
    status_code=HTTPStatus.CREATED,
    response_model=ApiResponse[QuadsGroupOut],
    dependencies=[ManageQuads],
)
async def create_quads_group(
    body: QuadsGroupCreate, session: Session, active_org: ActiveOrg
):
    group = QuadsGroup(short=body.short, long=body.long, uae=active_org)
    session.add(group)
    await session.commit()
    await session.refresh(group)

    return success_response(
        data=QuadsGroupOut.model_validate(group),
        message='Grupo de quadrinhos criado',
    )


@router.put(
    '/groups/{group_id}',
    summary='Atualizar grupo de quadrinhos',
    response_model=ApiResponse[QuadsGroupOut],
    dependencies=[ManageQuads],
)
async def update_quads_group(
    group_id: int,
    body: QuadsGroupUpdate,
    session: Session,
    active_org: ActiveOrg,
):
    group = await _get_group_scoped(group_id, session, active_org)

    for key, value in body.model_dump(exclude_unset=True).items():
        setattr(group, key, value)

    await session.commit()
    await session.refresh(group)

    return success_response(
        data=QuadsGroupOut.model_validate(group),
        message='Grupo de quadrinhos atualizado',
    )


@router.delete(
    '/groups/{group_id}',
    summary='Excluir grupo de quadrinhos',
    response_model=ApiResponse[None],
    dependencies=[ManageQuads],
)
async def delete_quads_group(
    group_id: int, session: Session, active_org: ActiveOrg
):
    group = await _get_group_scoped(group_id, session, active_org)

    has_type = await session.scalar(
        select(QuadsType.id).where(QuadsType.group_id == group_id).limit(1)
    )
    if has_type:
        raise HTTPException(
            status_code=HTTPStatus.CONFLICT,
            detail=(
                'Grupo possui tipos de quadrinho. Remova os tipos antes '
                'de excluir o grupo.'
            ),
        )

    await session.delete(group)
    await session.commit()

    return success_response(message='Grupo de quadrinhos removido')


@router.post(
    '/groups/{group_id}/types',
    summary='Criar tipo de quadrinho',
    status_code=HTTPStatus.CREATED,
    response_model=ApiResponse[QuadsTypeOut],
    dependencies=[ManageQuads],
)
async def create_quads_type(
    group_id: int,
    body: QuadsTypeCreate,
    session: Session,
    active_org: ActiveOrg,
):
    await _get_group_scoped(group_id, session, active_org)
    funcs = await _funcs_validas(body.funcs, session, active_org)

    type_db = QuadsType(group_id=group_id, short=body.short, long=body.long)
    session.add(type_db)
    await session.flush()
    session.add_all([QuadsFunc(type_id=type_db.id, func=f) for f in funcs])
    await session.commit()
    await session.refresh(type_db)

    return success_response(
        data=_type_out(type_db, funcs),
        message='Tipo de quadrinho criado',
    )


@router.put(
    '/types/{type_id}',
    summary='Atualizar tipo de quadrinho',
    response_model=ApiResponse[QuadsTypeOut],
    dependencies=[ManageQuads],
)
async def update_quads_type(
    type_id: int,
    body: QuadsTypeUpdate,
    session: Session,
    active_org: ActiveOrg,
):
    type_db = await _get_type_scoped(type_id, session, active_org)

    for key, value in body.model_dump(
        exclude_unset=True, exclude={'funcs'}
    ).items():
        setattr(type_db, key, value)

    if body.funcs is not None:
        funcs = await _funcs_validas(body.funcs, session, active_org)
        await session.execute(
            delete(QuadsFunc).where(QuadsFunc.type_id == type_id)
        )
        session.add_all([QuadsFunc(type_id=type_id, func=f) for f in funcs])

    await session.commit()
    await session.refresh(type_db)
    funcs_list = await _type_funcs(type_id, session)

    return success_response(
        data=_type_out(type_db, funcs_list),
        message='Tipo de quadrinho atualizado',
    )


@router.delete(
    '/types/{type_id}',
    summary='Excluir tipo de quadrinho',
    response_model=ApiResponse[None],
    dependencies=[ManageQuads],
)
async def delete_quads_type(
    type_id: int, session: Session, active_org: ActiveOrg
):
    type_db = await _get_type_scoped(type_id, session, active_org)

    has_quad = await session.scalar(
        select(Quad.id).where(Quad.type_id == type_id).limit(1)
    )
    if has_quad:
        raise HTTPException(
            status_code=HTTPStatus.CONFLICT,
            detail=(
                'Tipo possui quadrinhos registrados de tripulantes. '
                'Remova-os antes de excluir o tipo.'
            ),
        )

    await session.execute(
        delete(QuadsFunc).where(QuadsFunc.type_id == type_id)
    )
    await session.delete(type_db)
    await session.commit()

    return success_response(message='Tipo de quadrinho removido')
