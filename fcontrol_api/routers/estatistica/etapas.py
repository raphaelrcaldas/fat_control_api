from datetime import date
from http import HTTPStatus
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import Integer, select
from sqlalchemy import delete as sa_delete
from sqlalchemy import func as sql_func
from sqlalchemy.dialects.postgresql import ARRAY, aggregate_order_by
from sqlalchemy.ext.asyncio import AsyncSession

from fcontrol_api.database import get_session
from fcontrol_api.models.estatistica.etapa import (
    Etapa,
    HeavyCDS,
    Missao,
    OIEtapa,
    PqdEtapa,
    REVOEtapa,
    TipoMissao,
    TripEtapa,
)
from fcontrol_api.models.shared.posto_grad import PostoGrad
from fcontrol_api.models.shared.tripulantes import Tripulante
from fcontrol_api.models.shared.users import User
from fcontrol_api.schemas.estatistica.etapa import (
    EtapaBulkUpdate,
    EtapaCreate,
    EtapaDeleteOut,
    EtapaDetailOut,
    EtapaOut,
    EtapaPublic,
    EtapasPendentesOut,
    EtapaUpdate,
    MissaoComEtapasOut,
    MissaoPendenteOut,
)
from fcontrol_api.schemas.response import ApiResponse
from fcontrol_api.security import ActiveOrg, permission_checker
from fcontrol_api.services.etapas import (
    add_especificos,
    assert_anv_simulador_consistency,
    assert_no_anv_collision,
    assert_no_trip_collision,
    assert_tripulantes_da_org,
    compute_tvoo_minutes,
    fetch_especificos_data,
    fetch_oi_detail_data,
    fetch_oi_etapas,
    fetch_trip_data,
    like_safe,
)
from fcontrol_api.utils.path_ids import INTEGER_MAX, path_id
from fcontrol_api.utils.responses import success_response

Session = Annotated[AsyncSession, Depends(get_session)]

EtapaId = path_id('Etapa não encontrada', maximo=INTEGER_MAX)

router = APIRouter(prefix='/etapas', tags=['estatistica'])

# Lançamento de etapa é escrita de estatística: sem gate, qualquer
# token alcançava o CRUD inteiro.
ViewEtapa = Depends(permission_checker('estatistica.etapas', 'view'))
CreateEtapa = Depends(permission_checker('estatistica.etapas', 'create'))
UpdateEtapa = Depends(permission_checker('estatistica.etapas', 'update'))
DeleteEtapa = Depends(permission_checker('estatistica.etapas', 'delete'))

_ETAPA_UPDATE_FIELDS = frozenset({
    'data',
    'origem',
    'destino',
    'dep',
    'arr',
    'anv',
    'pousos',
    'tow',
    'pax',
    'carga',
    'comb',
    'lub',
    'nivel',
    'sagem',
    'parte1',
    'obs',
})


@router.get(
    '/',
    summary='Listar etapas voadas, agrupadas por missão',
    status_code=HTTPStatus.OK,
    response_model=ApiResponse[list[MissaoComEtapasOut]],
    dependencies=[ViewEtapa],
)
async def list_etapas(
    session: Session,
    active_org: ActiveOrg,
    data_ini: Annotated[date | None, Query()] = None,
    data_fim: Annotated[date | None, Query()] = None,
    origem: Annotated[str | None, Query(max_length=4)] = None,
    destino: Annotated[str | None, Query(max_length=4)] = None,
    anv: Annotated[list[str] | None, Query()] = None,
    esf_aer_id: Annotated[int | None, Query(gt=0, le=32_767)] = None,
    reg: Annotated[str | None, Query(pattern='^[dnv]$')] = None,
    tipo_missao_cod: Annotated[list[str] | None, Query()] = None,
    trip_search: Annotated[str | None, Query()] = None,
    funcao: Annotated[str | None, Query(max_length=3)] = None,
    is_simulador: Annotated[bool, Query()] = False,
    falta: Annotated[str | None, Query(pattern='^(sagem|parte1)$')] = None,
) -> ApiResponse[list[MissaoComEtapasOut]]:
    """Lista missoes com suas etapas, com filtros opcionais.

    Sem paginacao: a janela de datas do filtro e o que limita o volume.

    `funcao` filtra etapas onde existe um TripEtapa cuja func
    casa com o codigo informado. Quando combinado com
    `trip_search`, ambas as condicoes precisam ser satisfeitas
    pelo MESMO TripEtapa (AND na mesma linha do JOIN).

    `esf_aer_id` casa por id exato (o front envia o id escolhido num
    select fechado) — nao usar substring, pois `descricao` e coluna
    computada e a descricao sem subprograma e prefixo textual das que
    tem subprograma. `esf_aer_id`, `reg` e `tipo_missao_cod` casam na
    MESMA OI (um unico JOIN), nao em OIs diferentes da etapa.

    `falta` (`sagem` ou `parte1`) traz so as etapas sem aquela
    verificacao.

    `data_ini` posterior a `data_fim` retorna 422.
    """
    if data_ini and data_fim and data_ini > data_fim:
        raise HTTPException(
            status_code=HTTPStatus.UNPROCESSABLE_ENTITY,
            detail='A data inicial não pode ser posterior à data final',
        )

    # Passo 1: subquery de etapa_ids validos, escopada pela org ativa
    # via missao-pai.
    etapa_filter = (
        select(Etapa.id)
        .join(Missao, Missao.id == Etapa.missao_id)
        .where(
            Missao.uae == active_org,
            Missao.is_simulador.is_(is_simulador),
        )
    )

    if data_ini:
        etapa_filter = etapa_filter.where(Etapa.data >= data_ini)
    if data_fim:
        etapa_filter = etapa_filter.where(Etapa.data <= data_fim)
    if origem:
        etapa_filter = etapa_filter.where(
            Etapa.origem.ilike(f'{like_safe(origem)}%', escape='\\')
        )
    if destino:
        etapa_filter = etapa_filter.where(
            Etapa.destino.ilike(f'{like_safe(destino)}%', escape='\\')
        )
    if anv:
        etapa_filter = etapa_filter.where(Etapa.anv.in_(anv))
    if falta:
        coluna = Etapa.sagem if falta == 'sagem' else Etapa.parte1
        etapa_filter = etapa_filter.where(coluna.is_(False))

    needs_oi_join = any([esf_aer_id, reg, tipo_missao_cod])
    if needs_oi_join:
        etapa_filter = etapa_filter.join(OIEtapa, OIEtapa.etapa_id == Etapa.id)
        if esf_aer_id:
            etapa_filter = etapa_filter.where(OIEtapa.esf_aer_id == esf_aer_id)
        if reg:
            etapa_filter = etapa_filter.where(OIEtapa.reg == reg)
        if tipo_missao_cod:
            etapa_filter = etapa_filter.join(
                TipoMissao,
                TipoMissao.id == OIEtapa.tipo_missao_id,
            ).where(TipoMissao.cod.in_(tipo_missao_cod))

    if trip_search or funcao:
        etapa_filter = etapa_filter.join(
            TripEtapa, TripEtapa.etapa_id == Etapa.id
        )
        if trip_search:
            safe_trip = like_safe(trip_search)
            search_term = f'%{safe_trip}%'
            etapa_filter = (
                etapa_filter
                .join(
                    Tripulante,
                    Tripulante.id == TripEtapa.trip_id,
                )
                .join(User, User.id == Tripulante.user_id)
                .where(
                    sql_func.unaccent(User.nome_guerra).ilike(
                        sql_func.unaccent(search_term), escape='\\'
                    )
                    | sql_func.unaccent(Tripulante.trig).ilike(
                        sql_func.unaccent(search_term), escape='\\'
                    )
                )
            )
        if funcao:
            etapa_filter = etapa_filter.where(TripEtapa.func == funcao)

    if needs_oi_join or trip_search or funcao:
        etapa_filter = etapa_filter.distinct()

    valid_etapa_ids = etapa_filter.subquery()

    # Window function: min(data) por missao para ordenacao no SQL
    first_date_col = (
        sql_func
        .min(Etapa.data)
        .over(partition_by=Etapa.missao_id)
        .label('first_date')
    )

    etapas_result = await session.execute(
        select(Etapa, Missao, first_date_col)
        .where(Etapa.id.in_(select(valid_etapa_ids.c.id)))
        .join(Missao, Missao.id == Etapa.missao_id)
        .order_by(
            first_date_col.desc(),
            Etapa.missao_id.desc(),
            Etapa.data,
            Etapa.dep,
            Etapa.id,
        )
    )
    all_rows = etapas_result.all()

    if not all_rows:
        return success_response(data=[])

    # Query ja vem ordenada; dict preserva ordem de insercao
    etapas_all: list[Etapa] = []
    missoes: dict[int, Missao] = {}
    etapas_por_missao: dict[int, list[Etapa]] = {}
    for etapa, missao, _ in all_rows:
        etapas_all.append(etapa)
        if missao.id not in missoes:
            missoes[missao.id] = missao
            etapas_por_missao[missao.id] = []
        etapas_por_missao[missao.id].append(etapa)

    missao_ids_all = list(missoes.keys())
    etapa_ids = [e.id for e in etapas_all]

    oi_detail_data = await fetch_oi_detail_data(session, etapa_ids)
    trip_data = await fetch_trip_data(session, etapa_ids)
    pqd_data, revo_data, heavy_data = await fetch_especificos_data(
        session, etapa_ids
    )

    items = [
        MissaoComEtapasOut(
            id=missoes[mid].id,
            titulo=missoes[mid].titulo,
            obs=missoes[mid].obs,
            is_simulador=missoes[mid].is_simulador,
            etapas=[
                EtapaOut.model_validate(e).model_copy(
                    update={
                        'oi_etapas': oi_detail_data.get(e.id, []),
                        'tripulantes': trip_data.get(e.id, []),
                        'pqd': pqd_data.get(e.id, []),
                        'revo': revo_data.get(e.id, []),
                        'heavy_cds': heavy_data.get(e.id, []),
                    }
                )
                for e in etapas_por_missao[mid]
            ],
        )
        for mid in missao_ids_all
    ]

    return success_response(data=items)


@router.get(
    '/pendentes',
    summary='Listar etapas com SAGEM ou Parte 1 pendente',
    status_code=HTTPStatus.OK,
    response_model=ApiResponse[EtapasPendentesOut],
    dependencies=[ViewEtapa],
)
async def list_etapas_pendentes(
    session: Session,
    active_org: ActiveOrg,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    is_simulador: bool = False,
) -> ApiResponse[EtapasPendentesOut]:
    """Etapas sem SAGEM e/ou sem Parte 1, agrupadas por missao.

    A varredura e deliberadamente **sem filtro de data**: o alerta que
    consome esta rota existe justamente para pescar a missao antiga que
    ficou fora da janela do filtro da tela. Precisa vir declarada antes de
    `/{id}`, senao o path casa com a rota de detalhe e reprova em 422.

    Por padrao consulta voos; `is_simulador=true` consulta exclusivamente
    sessoes de simulador, que tambem possuem verificacao de SAGEM e ficha.

    `primeira_data`/`ultima_data` sao o intervalo das etapas **pendentes**
    da missao (nao de todas), o que deixa a tela decidir sozinha se a
    pendencia caiu fora da janela que o usuario esta vendo.

    Uma unica query: o `array_agg` ordenado entrega a etapa pendente mais
    antiga de cada missao junto com a agregacao. `limit` corta so a lista
    detalhada — os totais continuam globais.

    Com `is_simulador=true` ha uma segunda query (so para as missoes
    devolvidas) que preenche `trigramas` com a dupla de cada missao,
    ordenada por antiguidade e considerando TODAS as etapas da missao,
    nao apenas as pendentes. Em voos o campo vai vazio e a query nao roda.
    """
    pendente = Etapa.sagem.is_(False) | Etapa.parte1.is_(False)

    grupos = (
        await session.execute(
            select(
                Etapa.missao_id,
                Missao.titulo,
                sql_func.count().label('total'),
                # [1] = primeiro elemento (array do PG e 1-based): a etapa
                # pendente mais antiga, que ancora o link da tela.
                sql_func.array_agg(
                    aggregate_order_by(
                        Etapa.id, Etapa.data, Etapa.dep, Etapa.id
                    ),
                    type_=ARRAY(Integer),
                )[1].label('etapa_id'),
                sql_func.min(Etapa.data).label('primeira_data'),
                sql_func.max(Etapa.data).label('ultima_data'),
            )
            .join(Missao, Missao.id == Etapa.missao_id)
            .where(
                Missao.uae == active_org,
                Missao.is_simulador.is_(is_simulador),
                pendente,
            )
            .group_by(Etapa.missao_id, Missao.titulo)
            # Mais antiga primeiro: e a que corre risco de passar batido.
            .order_by(sql_func.min(Etapa.data), Etapa.missao_id)
        )
    ).all()

    recortadas = grupos[:limit]
    trigramas_por_missao: dict[int, list[str]] = {}
    if is_simulador and recortadas:
        trig_rows = await session.execute(
            select(Etapa.missao_id, Tripulante.trig)
            .select_from(TripEtapa)
            .join(Etapa, Etapa.id == TripEtapa.etapa_id)
            .join(Missao, Missao.id == Etapa.missao_id)
            .join(Tripulante, Tripulante.id == TripEtapa.trip_id)
            .join(User, User.id == Tripulante.user_id)
            .join(PostoGrad, PostoGrad.short == User.p_g)
            .where(
                Missao.uae == active_org,
                Etapa.missao_id.in_([g.missao_id for g in recortadas]),
            )
            # Espelha o client (`compareByAntiguidade` + desempate por
            # trip_id em simulador/helpers/sessoes.ts): posto, `ult_promo`
            # nulo PRIMEIRO (o client o trata como ""), `ant_rel` nulo
            # como 0 e, por fim, `Tripulante.id` (= `TripEtapa.trip_id`).
            .order_by(
                PostoGrad.ant.asc(),
                User.ult_promo.asc().nulls_first(),
                sql_func.coalesce(User.ant_rel, 0).asc(),
                Tripulante.id.asc(),
            )
        )
        for missao_id, trig in trig_rows.all():
            trigs = trigramas_por_missao.setdefault(missao_id, [])
            # Substituicao de piloto pode gerar mais de dois; sem repetir.
            if trig not in trigs:
                trigs.append(trig)

    return success_response(
        data=EtapasPendentesOut(
            total=sum(g.total for g in grupos),
            total_missoes=len(grupos),
            missoes=[
                MissaoPendenteOut(
                    missao_id=g.missao_id,
                    titulo=g.titulo,
                    etapa_id=g.etapa_id,
                    primeira_data=g.primeira_data,
                    ultima_data=g.ultima_data,
                    total=g.total,
                    trigramas=trigramas_por_missao.get(g.missao_id, []),
                )
                for g in recortadas
            ],
        )
    )


@router.get(
    '/{id}',
    summary='Obter etapa voada',
    status_code=HTTPStatus.OK,
    response_model=ApiResponse[EtapaDetailOut],
    dependencies=[ViewEtapa],
)
async def get_etapa_detail(
    id: EtapaId, session: Session, active_org: ActiveOrg
) -> ApiResponse[EtapaDetailOut]:
    etapa = await session.scalar(
        select(Etapa)
        .join(Missao, Missao.id == Etapa.missao_id)
        .where(Etapa.id == id, Missao.uae == active_org)
    )
    if not etapa:
        raise HTTPException(
            status_code=HTTPStatus.NOT_FOUND,
            detail='Etapa não encontrada',
        )

    oi_etapas = await fetch_oi_etapas(session, id)
    trip_data = await fetch_trip_data(session, [id])
    tripulantes = trip_data.get(id, [])
    pqd_data, revo_data, heavy_data = await fetch_especificos_data(
        session, [id]
    )

    detail = EtapaDetailOut.model_validate(etapa).model_copy(
        update={
            'tripulantes': tripulantes,
            'oi_etapas': oi_etapas,
            'pqd': pqd_data.get(id, []),
            'revo': revo_data.get(id, []),
            'heavy_cds': heavy_data.get(id, []),
        }
    )

    return success_response(data=detail)


@router.post(
    '/',
    summary='Criar etapa voada',
    status_code=HTTPStatus.CREATED,
    response_model=ApiResponse[EtapaPublic],
    dependencies=[CreateEtapa],
)
async def create_etapa(
    data: EtapaCreate, session: Session, active_org: ActiveOrg
) -> ApiResponse[EtapaPublic]:
    """Cria uma nova etapa com tripulantes e OIs.

    tvoo eh campo Computed (arr - dep) — validamos o tvoo
    enviado pelo cliente para checar a soma das OIs.
    """
    # A etapa herda o escopo da missão-pai: a missão precisa pertencer
    # à org ativa (impede anexar etapa à missão de outra unidade).
    missao = await session.scalar(
        select(Missao).where(
            Missao.id == data.missao_id,
            Missao.uae == active_org,
        )
    )
    if not missao:
        raise HTTPException(
            status_code=HTTPStatus.NOT_FOUND,
            detail='Missão não encontrada',
        )

    if data.oi_etapas:
        soma_oi = sum(oi.tvoo for oi in data.oi_etapas)
        if soma_oi != data.tvoo:
            raise HTTPException(
                status_code=HTTPStatus.UNPROCESSABLE_ENTITY,
                detail=(
                    f'Soma dos tvoo das OIs ({soma_oi}) '
                    f'não confere com tvoo da etapa '
                    f'({data.tvoo})'
                ),
            )

    try:
        await assert_tripulantes_da_org(
            session,
            trip_ids=[t.trip_id for t in data.tripulantes],
            uae=active_org,
        )
        await assert_anv_simulador_consistency(
            session,
            pairs=[(data.anv, missao.is_simulador)],
        )
        if not missao.is_simulador:
            await assert_no_anv_collision(
                session,
                data=data.data,
                anv=data.anv,
                dep=data.dep,
                arr=data.arr,
                active_org=active_org,
            )
        await assert_no_trip_collision(
            session,
            data=data.data,
            dep=data.dep,
            arr=data.arr,
            trip_ids=[t.trip_id for t in data.tripulantes],
            active_org=active_org,
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=HTTPStatus.UNPROCESSABLE_ENTITY,
            detail=str(exc),
        ) from exc

    etapa = Etapa(
        missao_id=data.missao_id,
        data=data.data,
        origem=data.origem.upper(),
        destino=data.destino.upper(),
        dep=data.dep,
        arr=data.arr,
        anv=data.anv.upper(),
        pousos=data.pousos,
        tow=data.tow,
        pax=data.pax,
        carga=data.carga,
        comb=data.comb,
        lub=data.lub,
        nivel=data.nivel,
        sagem=data.sagem,
        parte1=data.parte1,
        obs=data.obs,
    )
    session.add(etapa)
    await session.flush()

    for t in data.tripulantes:
        session.add(
            TripEtapa(
                etapa_id=etapa.id,
                func=t.func,
                func_bordo=t.func_bordo,
                trip_id=t.trip_id,
            )
        )

    for oi in data.oi_etapas:
        session.add(
            OIEtapa(
                etapa_id=etapa.id,
                esf_aer_id=oi.esf_aer_id,
                tipo_missao_id=oi.tipo_missao_id,
                reg=oi.reg,
                tvoo=oi.tvoo,
            )
        )

    add_especificos(
        session,
        etapa.id,
        pqd=data.pqd,
        revo=data.revo,
        heavy_cds=data.heavy_cds,
    )

    await session.commit()
    await session.refresh(etapa)
    return success_response(
        data=EtapaPublic.model_validate(etapa),
        message='Etapa criada com sucesso',
    )


@router.patch(
    '/bulk',
    summary='Atualizar SAGEM e Parte 1 de etapas em lote',
    status_code=HTTPStatus.OK,
    response_model=ApiResponse[None],
    dependencies=[UpdateEtapa],
)
async def bulk_update_etapas(
    data: EtapaBulkUpdate,
    session: Session,
    active_org: ActiveOrg,
) -> ApiResponse[None]:
    """Atualiza SAGEM/Parte 1 em lote, com escopo e commit atomicos."""
    etapas = list(
        (
            await session.scalars(
                select(Etapa)
                .join(Missao, Missao.id == Etapa.missao_id)
                .where(
                    Etapa.id.in_(data.ids),
                    Missao.uae == active_org,
                )
                .with_for_update(of=Etapa)
            )
        ).all()
    )

    # Nao revela se o id ausente pertence a outra organizacao e, sobretudo,
    # nao aplica um lote parcial quando uma etapa saiu do escopo ou foi
    # removida desde a selecao.
    if len(etapas) != len(data.ids):
        raise HTTPException(
            status_code=HTTPStatus.NOT_FOUND,
            detail='Uma ou mais etapas não foram encontradas',
        )

    updates = data.data.model_dump(exclude_none=True)
    for etapa in etapas:
        for field, value in updates.items():
            setattr(etapa, field, value)

    await session.commit()
    return success_response(
        message=f'{len(etapas)} etapa(s) atualizada(s) com sucesso',
    )


@router.put(
    '/{id}',
    summary='Atualizar etapa voada',
    status_code=HTTPStatus.OK,
    response_model=ApiResponse[EtapaPublic],
    dependencies=[UpdateEtapa],
)
async def update_etapa(
    id: EtapaId, data: EtapaUpdate, session: Session, active_org: ActiveOrg
) -> ApiResponse[EtapaPublic]:
    """Atualiza uma etapa existente.

    tvoo eh campo Computed — nao pode ser atualizado
    diretamente. Se oi_etapas fornecido, valida soma
    contra tvoo do payload ou do banco.
    """
    row = (
        await session.execute(
            select(Etapa, Missao.is_simulador)
            .join(Missao, Missao.id == Etapa.missao_id)
            .where(Etapa.id == id, Missao.uae == active_org)
        )
    ).first()
    if not row:
        raise HTTPException(
            status_code=HTTPStatus.NOT_FOUND,
            detail='Etapa não encontrada',
        )
    etapa, is_simulador = row

    new_data = data.data if data.data is not None else etapa.data
    new_anv = data.anv if data.anv is not None else etapa.anv
    new_dep = data.dep if data.dep is not None else etapa.dep
    new_arr = data.arr if data.arr is not None else etapa.arr

    # tvoo eh Computed no banco (arr - dep). Recalculamos o valor que o
    # banco produzira apos a atualizacao para (1) validar crosses-day —
    # EtapaUpdate nao herda o validador de EtapaBase — e (2) conferir a
    # soma das OIs contra o tvoo NOVO, nao o antigo.
    new_tvoo = compute_tvoo_minutes(new_dep, new_arr)
    if new_tvoo is None:
        raise HTTPException(
            status_code=HTTPStatus.UNPROCESSABLE_ENTITY,
            detail=(
                'Etapa não pode atravessar o dia. O horário de pouso '
                'deve ser maior que o de decolagem (00:00 é aceito como '
                'fim do dia).'
            ),
        )

    # OIs efetivas apos o update: as enviadas (replace completo) ou as
    # ja persistidas quando o cliente nao mexe nelas. Existindo OIs, a
    # soma dos tvoo tem de bater com o tvoo novo da etapa.
    if data.oi_etapas is not None:
        soma_oi = sum(oi.tvoo for oi in data.oi_etapas)
        has_ois = bool(data.oi_etapas)
    else:
        soma_oi = (
            await session.scalar(
                select(sql_func.sum(OIEtapa.tvoo)).where(
                    OIEtapa.etapa_id == id
                )
            )
        ) or 0
        has_ois = soma_oi > 0
    if has_ois and soma_oi != new_tvoo:
        raise HTTPException(
            status_code=HTTPStatus.UNPROCESSABLE_ENTITY,
            detail=(
                f'Soma das OIs ({soma_oi} min) deve ser igual ao '
                f'tvoo da etapa ({new_tvoo} min)'
            ),
        )

    if data.tripulantes is not None:
        new_trip_ids = [t.trip_id for t in data.tripulantes]
    else:
        existing_trips = await session.scalars(
            select(TripEtapa.trip_id).where(TripEtapa.etapa_id == id)
        )
        new_trip_ids = list(existing_trips.all())

    try:
        # Só o que o cliente ENVIOU: quando `data.tripulantes` e None,
        # `new_trip_ids` vem do banco, e dado legado nao pode travar
        # uma edicao que nem mexe na tripulacao.
        if data.tripulantes is not None:
            await assert_tripulantes_da_org(
                session,
                trip_ids=new_trip_ids,
                uae=active_org,
            )
        await assert_anv_simulador_consistency(
            session,
            pairs=[(new_anv, is_simulador)],
        )
        if not is_simulador:
            await assert_no_anv_collision(
                session,
                data=new_data,
                anv=new_anv,
                dep=new_dep,
                arr=new_arr,
                active_org=active_org,
                exclude_ids=[id],
            )
        await assert_no_trip_collision(
            session,
            data=new_data,
            dep=new_dep,
            arr=new_arr,
            trip_ids=new_trip_ids,
            active_org=active_org,
            exclude_ids=[id],
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=HTTPStatus.UNPROCESSABLE_ENTITY,
            detail=str(exc),
        ) from exc

    updates = data.model_dump(exclude_unset=True)
    for key in ('tripulantes', 'oi_etapas', 'tvoo'):
        updates.pop(key, None)

    for campo, valor in updates.items():
        if campo not in _ETAPA_UPDATE_FIELDS:
            continue
        if campo == 'origem' and valor is not None:
            etapa.origem = valor.upper()
        elif campo == 'destino' and valor is not None:
            etapa.destino = valor.upper()
        elif campo == 'anv' and valor is not None:
            etapa.anv = valor.upper()
        else:
            setattr(etapa, campo, valor)

    if data.tripulantes is not None:
        await session.execute(
            sa_delete(TripEtapa).where(TripEtapa.etapa_id == id)
        )
        await session.flush()
        for t in data.tripulantes:
            session.add(
                TripEtapa(
                    etapa_id=id,
                    func=t.func,
                    func_bordo=t.func_bordo,
                    trip_id=t.trip_id,
                )
            )

    if data.oi_etapas is not None:
        await session.execute(sa_delete(OIEtapa).where(OIEtapa.etapa_id == id))
        await session.flush()
        for oi in data.oi_etapas:
            session.add(
                OIEtapa(
                    etapa_id=id,
                    esf_aer_id=oi.esf_aer_id,
                    tipo_missao_id=oi.tipo_missao_id,
                    reg=oi.reg,
                    tvoo=oi.tvoo,
                )
            )

    # Especificos: replace completo por tipo informado (None = nao mexe).
    if data.pqd is not None:
        await session.execute(
            sa_delete(PqdEtapa).where(PqdEtapa.etapa_id == id)
        )
    if data.revo is not None:
        await session.execute(
            sa_delete(REVOEtapa).where(REVOEtapa.etapa_id == id)
        )
    if data.heavy_cds is not None:
        await session.execute(
            sa_delete(HeavyCDS).where(HeavyCDS.etapa_id == id)
        )
    if (
        data.pqd is not None
        or data.revo is not None
        or data.heavy_cds is not None
    ):
        await session.flush()
        add_especificos(
            session,
            id,
            pqd=data.pqd or [],
            revo=data.revo or [],
            heavy_cds=data.heavy_cds or [],
        )

    await session.commit()
    await session.refresh(etapa)
    return success_response(
        data=EtapaPublic.model_validate(etapa),
        message='Etapa atualizada com sucesso',
    )


@router.delete(
    '/{id}',
    summary='Excluir etapa voada (e a missão, se for a última)',
    status_code=HTTPStatus.OK,
    response_model=ApiResponse[EtapaDeleteOut],
    dependencies=[DeleteEtapa],
)
async def delete_etapa(
    id: EtapaId, session: Session, active_org: ActiveOrg
) -> ApiResponse[EtapaDeleteOut]:
    """Remove uma etapa e seus dados vinculados.

    Era a ultima etapa da missao? A missao vai junto. `list_etapas`
    parte de `select(Etapa, Missao)` com join: missao sem etapa nunca
    aparece na listagem, ficando invisivel e inalcancavel pela UI —
    linha morta consumindo id SMALLINT para sempre. A criacao ja paga
    o preco de adiar a missao ate a 1a etapa justamente para nao gerar
    orfa (ver `docs/ai/notes/dominio.md`); a invariante tem de valer
    nos dois sentidos.
    """
    etapa = await session.scalar(
        select(Etapa)
        .join(Missao, Missao.id == Etapa.missao_id)
        .where(Etapa.id == id, Missao.uae == active_org)
    )
    if not etapa:
        raise HTTPException(
            status_code=HTTPStatus.NOT_FOUND,
            detail='Etapa não encontrada',
        )

    missao_id = etapa.missao_id

    await session.execute(sa_delete(TripEtapa).where(TripEtapa.etapa_id == id))
    await session.execute(sa_delete(OIEtapa).where(OIEtapa.etapa_id == id))
    await session.execute(sa_delete(PqdEtapa).where(PqdEtapa.etapa_id == id))
    await session.execute(sa_delete(REVOEtapa).where(REVOEtapa.etapa_id == id))
    await session.execute(sa_delete(HeavyCDS).where(HeavyCDS.etapa_id == id))

    await session.delete(etapa)
    await session.flush()

    restantes = await session.scalar(
        select(sql_func.count())
        .select_from(Etapa)
        .where(Etapa.missao_id == missao_id)
    )
    orfa = not restantes
    if orfa:
        missao = await session.get(Missao, missao_id)
        if missao:
            await session.delete(missao)

    await session.commit()
    return success_response(
        data=EtapaDeleteOut(missao_removida=orfa),
        message=(
            'Etapa e missão excluídas com sucesso'
            if orfa
            else 'Etapa excluída com sucesso'
        ),
    )
