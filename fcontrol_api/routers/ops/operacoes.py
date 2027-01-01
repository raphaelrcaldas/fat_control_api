"""Router do módulo Operações / Manobras / Exercícios."""

from collections import defaultdict
from datetime import date
from http import HTTPStatus
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import delete, distinct, or_
from sqlalchemy import func as sql_func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.future import select

from fcontrol_api.database import get_session
from fcontrol_api.models.estatistica.esf_aer import EsforcoAereo
from fcontrol_api.models.estatistica.etapa import (
    Etapa,
    HeavyCDS,
    Missao,
    OIEtapa,
    PqdEtapa,
    REVOEtapa,
    TripEtapa,
)
from fcontrol_api.models.shared.aeronaves import Aeronave, ProjetoAnv
from fcontrol_api.models.shared.operacao import (
    Operacao,
    OperacaoEtapa,
    OperacaoPessoal,
)
from fcontrol_api.models.shared.tripulantes import Tripulante
from fcontrol_api.models.shared.users import User
from fcontrol_api.schemas.ops.operacao import (
    AssociarEtapas,
    AssociarResult,
    CidadeMini,
    EsforcoBloco,
    EsforcoRow,
    EtapaCandidata,
    OperacaoCreate,
    OperacaoDetail,
    OperacaoEtapaRow,
    OperacaoKpis,
    OperacaoListItem,
    OperacaoListResponse,
    OperacaoPessoalIn,
    OperacaoPessoalLote,
    OperacaoPessoalOut,
    OperacaoTabCounts,
    OperacaoUpdate,
    PeriodoPessoal,
    PessoalFaltante,
    PessoalLoteResult,
    SeboFuncao,
    SeboFuncaoRow,
    SeboRow,
)
from fcontrol_api.schemas.response import ApiErrorResponse, ApiResponse
from fcontrol_api.schemas.users import UserPublic
from fcontrol_api.security import (
    ActiveOrg,
    has_org_permission,
    permission_checker,
)
from fcontrol_api.services.logs import log_user_action
from fcontrol_api.utils.responses import success_response
from fcontrol_api.utils.strings import escape_like

Session = Annotated[AsyncSession, Depends(get_session)]

router = APIRouter(prefix='/operacoes', tags=['operacoes'])

ViewOper = Depends(permission_checker('ops.operacoes', 'view'))
CreateOper = Depends(permission_checker('ops.operacoes', 'create'))
UpdateOper = Depends(permission_checker('ops.operacoes', 'update'))
DeleteOper = Depends(permission_checker('ops.operacoes', 'delete'))

# Compor a operação (pendurar etapa, lotar militar) é permissão à parte de
# criar a operação: quem monta o efetivo não necessariamente abre operação.
# O front já separava esses botões; o backend cobrava só `ops.operacoes` e
# ficava mais grosso que a UI que ele deveria sustentar.
CreateEtapaOper = Depends(permission_checker('ops.operacoes.etapas', 'create'))
DeleteEtapaOper = Depends(permission_checker('ops.operacoes.etapas', 'delete'))
ViewMilitarOper = Depends(permission_checker('ops.operacoes.militar', 'view'))
CreateMilitarOper = Depends(
    permission_checker('ops.operacoes.militar', 'create')
)
UpdateMilitarOper = Depends(
    permission_checker('ops.operacoes.militar', 'update')
)
DeleteMilitarOper = Depends(
    permission_checker('ops.operacoes.militar', 'delete')
)


def _dias(inicio, fim) -> int:
    return (fim - inicio).days + 1


def _etapa_ids_subq(op_id: int):
    """Subquery com os ids de etapa vinculados à operação."""
    return (
        select(OperacaoEtapa.etapa_id)
        .where(OperacaoEtapa.operacao_id == op_id)
        .scalar_subquery()
    )


async def _get_op(
    session: AsyncSession,
    op_id: int,
    active_org: str,
    *,
    travar: bool = False,
) -> Operacao:
    """`travar`: para quem confere e grava período. O banco não impede períodos
    cruzados, e a trava põe as gravações da operação em fila."""
    query = select(Operacao).where(
        Operacao.id == op_id,
        Operacao.uae == active_org,
    )
    if travar:
        query = query.with_for_update(of=Operacao)
    op = await session.scalar(query)
    if not op:
        raise HTTPException(
            status_code=HTTPStatus.NOT_FOUND,
            detail='Operação não encontrada',
        )
    return op


def _ranking_sebo(rows) -> list[tuple[int, dict]]:
    """Soma as linhas por tripulante e ordena: mais horas primeiro; no empate,
    o último voo mais distante na operação e, no mesmo dia, o mais antigo."""
    por_trip: dict[int, dict] = {}
    for r in rows:
        d = por_trip.setdefault(
            r.trip_id,
            {
                'militar': r,
                'horas': 0,
                'etapas': 0,
                'funcs': {},
                'posicoes': {},
                'ult_voo': r.ult_voo,
            },
        )
        d['horas'] += r.horas
        d['etapas'] += r.etapas
        d['funcs'][r.func] = d['funcs'].get(r.func, 0) + r.etapas
        d['posicoes'][r.func_bordo] = r.horas
        d['ult_voo'] = max(d['ult_voo'], r.ult_voo)
    return sorted(
        por_trip.items(),
        key=lambda item: (
            -item[1]['horas'],
            item[1]['ult_voo'],
            item[1]['militar'].antiguidade,
            item[0],
        ),
    )


def _erro_operacao(exc: IntegrityError) -> HTTPException:
    """Mapeia a violação de constraint para uma resposta legível."""
    msg = str(exc.orig)
    if 'uq_operacao_uae_nome' in msg:
        return HTTPException(
            status_code=HTTPStatus.CONFLICT,
            detail='Já existe uma operação com esse nome nesta unidade',
        )
    if 'cidade_id' in msg:
        return HTTPException(
            status_code=HTTPStatus.BAD_REQUEST,
            detail='Cidade inválida',
        )
    return HTTPException(
        status_code=HTTPStatus.CONFLICT,
        detail='Conflito ao salvar a operação; tente novamente',
    )


def _list_item(
    op: Operacao, horas: int, etapas: int, anv: int
) -> OperacaoListItem:
    return OperacaoListItem(
        id=op.id,
        numero=op.numero,
        nome=op.nome,
        tipo=op.tipo,
        status=op.status,
        documento_referencia=op.documento_referencia,
        cidade=CidadeMini.model_validate(op.cidade) if op.cidade else None,
        data_inicio=op.data_inicio,
        data_fim=op.data_fim,
        dias=_dias(op.data_inicio, op.data_fim),
        horas=horas,
        etapas=etapas,
        anv=anv,
    )


def _pessoal_out(p: OperacaoPessoal) -> OperacaoPessoalOut:
    return OperacaoPessoalOut(
        id=p.id,
        user=UserPublic.model_validate(p.user),
        func=p.func,
        sit=p.sit,
        data_ingresso=p.data_ingresso,
        data_regresso=p.data_regresso,
        dias=_dias(p.data_ingresso, p.data_regresso),
    )


# --------------------------------------------------------------------------- #
# Lista
# --------------------------------------------------------------------------- #
@router.get(
    '/',
    summary='Listar operações',
    response_model=ApiResponse[OperacaoListResponse],
    dependencies=[ViewOper],
)
async def list_operacoes(
    session: Session,
    active_org: ActiveOrg,
    status: Annotated[str | None, Query()] = None,
    tipo: Annotated[str | None, Query()] = None,
    date_start: Annotated[date | None, Query()] = None,
    date_end: Annotated[date | None, Query()] = None,
    q: Annotated[str | None, Query()] = None,
):
    filtros = [Operacao.uae == active_org]
    if tipo:
        filtros.append(Operacao.tipo == tipo)
    if date_start:
        filtros.append(Operacao.data_fim >= date_start)
    if date_end:
        filtros.append(Operacao.data_inicio <= date_end)
    if q:
        like = sql_func.unaccent(f'%{escape_like(q)}%')
        filtros.append(
            or_(
                sql_func.unaccent(Operacao.nome).ilike(like),
                sql_func.unaccent(Operacao.documento_referencia).ilike(like),
            )
        )

    # Contadores das abas: seguem os demais filtros, menos o de status.
    counts_rows = await session.execute(
        select(Operacao.status, sql_func.count())
        .where(*filtros)
        .group_by(Operacao.status)
    )
    by_status = {s: c for s, c in counts_rows.all()}
    counts = OperacaoTabCounts(
        todas=sum(by_status.values()),
        andamento=by_status.get('andamento', 0),
        encerrada=by_status.get('encerrada', 0),
        planejada=by_status.get('planejada', 0),
        cancelada=by_status.get('cancelada', 0),
    )

    query = select(Operacao).where(*filtros)
    if status:
        query = query.where(Operacao.status == status)
    query = query.order_by(Operacao.data_inicio.desc(), Operacao.id.desc())

    ops = (await session.scalars(query)).unique().all()

    op_ids = [o.id for o in ops]
    agg: dict[int, tuple[int, int, int]] = {}
    if op_ids:
        agg_rows = await session.execute(
            select(
                OperacaoEtapa.operacao_id,
                sql_func.coalesce(sql_func.sum(Etapa.tvoo), 0),
                sql_func.count(Etapa.id),
                sql_func.count(distinct(Etapa.anv)),
            )
            .join(Etapa, Etapa.id == OperacaoEtapa.etapa_id)
            .where(OperacaoEtapa.operacao_id.in_(op_ids))
            .group_by(OperacaoEtapa.operacao_id)
        )
        agg = {r[0]: (r[1], r[2], r[3]) for r in agg_rows.all()}

    items = [_list_item(o, *agg.get(o.id, (0, 0, 0))) for o in ops]

    return success_response(
        data=OperacaoListResponse(items=items, counts=counts)
    )


# --------------------------------------------------------------------------- #
# Criar
# --------------------------------------------------------------------------- #
@router.post(
    '/',
    summary='Criar operação',
    status_code=HTTPStatus.CREATED,
    response_model=ApiResponse[OperacaoListItem],
    responses={
        HTTPStatus.BAD_REQUEST: {
            'model': ApiErrorResponse,
            'description': 'Cidade inválida.',
        },
        HTTPStatus.CONFLICT: {
            'model': ApiErrorResponse,
            'description': 'Já existe operação com esse nome na unidade.',
        },
    },
)
async def create_operacao(
    payload: OperacaoCreate,
    session: Session,
    active_org: ActiveOrg,
    user: Annotated[User, CreateOper],
):
    """Abre uma operação na organização ativa; exige `ops.operacoes.create`.

    O número é sequencial por organização e atribuído aqui.
    """
    # `numero` é max+1 por org: creates concorrentes podem colidir no
    # uq_operacao_uae_numero — nesse caso recalcula e tenta de novo.
    tentativas = 3
    for tentativa in range(tentativas):
        max_num = await session.scalar(
            select(sql_func.max(Operacao.numero)).where(
                Operacao.uae == active_org
            )
        )
        op = Operacao(
            numero=(max_num or 0) + 1,
            nome=payload.nome,
            tipo=payload.tipo,
            cidade_id=payload.cidade_id,
            data_inicio=payload.data_inicio,
            data_fim=payload.data_fim,
            status=payload.status,
            uae=active_org,
            created_by=user.id,
            documento_referencia=payload.documento_referencia,
            obs=payload.obs,
            valor_diarias=payload.valor_diarias,
        )
        session.add(op)
        try:
            await session.commit()
            break
        except IntegrityError as exc:
            await session.rollback()
            colidiu_numero = 'uq_operacao_uae_numero' in str(exc.orig)
            if colidiu_numero and tentativa < tentativas - 1:
                continue
            raise _erro_operacao(exc) from exc

    await session.refresh(op)
    await log_user_action(
        session=session,
        user_id=user.id,
        action='create',
        resource='ops.operacoes',
        resource_id=op.id,
    )
    await session.commit()

    return success_response(
        data=_list_item(op, 0, 0, 0),
        message='Operação criada com sucesso',
    )


# --------------------------------------------------------------------------- #
# Detalhe (KPIs + esforço + pau de sebo)
# --------------------------------------------------------------------------- #
async def _sebo(
    session: AsyncSession, in_op
) -> tuple[list[SeboRow], list[SeboFuncao]]:
    """Horas por tripulante na operação: somadas e por função."""
    sebo_result = await session.execute(
        select(
            TripEtapa.trip_id,
            TripEtapa.func,
            TripEtapa.func_bordo,
            User.p_g,
            User.nome_guerra,
            Tripulante.oper,
            Tripulante.func.label('func_cadastro'),
            User.antiguidade.label('antiguidade'),
            sql_func.coalesce(sql_func.sum(Etapa.tvoo), 0).label('horas'),
            sql_func.count(distinct(Etapa.id)).label('etapas'),
            sql_func.max(Etapa.data).label('ult_voo'),
        )
        .join(Etapa, Etapa.id == TripEtapa.etapa_id)
        .join(Tripulante, Tripulante.id == TripEtapa.trip_id)
        .join(User, User.id == Tripulante.user_id)
        .where(in_op)
        .group_by(
            TripEtapa.trip_id,
            TripEtapa.func,
            TripEtapa.func_bordo,
            Tripulante.id,
            User.id,
        )
    )
    sebo_rows = sebo_result.all()
    sebo = [
        SeboRow(
            trip_id=trip_id,
            nome=f'{d["militar"].p_g} {d["militar"].nome_guerra}',
            p_g=d['militar'].p_g,
            nome_guerra=d['militar'].nome_guerra,
            oper=d['militar'].oper,
            func=max(
                d['funcs'],
                key=lambda func, d=d: (
                    d['funcs'][func],
                    func == d['militar'].func_cadastro,
                    func,
                ),
            ),
            etapas=d['etapas'],
            horas=d['horas'],
        )
        for trip_id, d in _ranking_sebo(sebo_rows)
    ]
    sebo_funcoes = [
        SeboFuncao(
            func=func,
            militares=[
                SeboFuncaoRow(
                    trip_id=trip_id,
                    p_g=d['militar'].p_g,
                    nome_guerra=d['militar'].nome_guerra,
                    oper=d['militar'].oper,
                    antiguidade=d['militar'].antiguidade,
                    etapas=d['etapas'],
                    horas=d['horas'],
                    posicoes=d['posicoes'],
                )
                for trip_id, d in _ranking_sebo(
                    r for r in sebo_rows if r.func == func
                )
            ],
        )
        for func in sorted({r.func for r in sebo_rows})
    ]
    return sebo, sebo_funcoes


@router.get(
    '/{op_id}',
    summary='Obter operação',
    response_model=ApiResponse[OperacaoDetail],
    responses={
        HTTPStatus.NOT_FOUND: {
            'model': ApiErrorResponse,
            'description': 'Operação inexistente ou de outra organização.',
        },
    },
)
async def get_operacao(
    op_id: int,
    session: Session,
    active_org: ActiveOrg,
    user: Annotated[User, ViewOper],
):
    """Dados da operação e os totais das etapas associadas a ela.

    Só operações da organização ativa; exige `ops.operacoes.view`. Sem
    `ops.operacoes.sebo.view`, `sebo` e `sebo_funcoes` vêm nulos.

    `sebo` traz as horas por tripulante na operação: mais horas primeiro;
    com as mesmas horas, quem está há mais tempo sem voar na operação e, no
    mesmo dia, o mais antigo. Nele, as horas somam todas as funções do
    tripulante; `sebo_funcoes` traz o mesmo ranking dentro de cada função,
    com as horas por posição a bordo.
    """
    op = await _get_op(session, op_id, active_org)
    etapa_ids = _etapa_ids_subq(op.id)
    in_op = Etapa.id.in_(etapa_ids)

    kpi = (
        await session.execute(
            select(
                sql_func.coalesce(sql_func.sum(Etapa.tvoo), 0),
                sql_func.count(Etapa.id),
                sql_func.count(distinct(Etapa.anv)),
                sql_func.coalesce(sql_func.sum(Etapa.pax), 0),
                sql_func.coalesce(sql_func.sum(Etapa.carga), 0),
                sql_func.coalesce(sql_func.sum(Etapa.comb), 0),
                sql_func.coalesce(sql_func.sum(Etapa.lub), 0),
                sql_func.count(distinct(Etapa.missao_id)),
            ).where(in_op)
        )
    ).one()

    modelos = (
        await session.scalar(
            select(sql_func.count(distinct(ProjetoAnv.modelo)))
            .select_from(Etapa)
            .join(Aeronave, Aeronave.matricula == Etapa.anv)
            .join(ProjetoAnv, ProjetoAnv.id_projeto == Aeronave.projeto)
            # Simulador tem projeto próprio, mas não é outro modelo voado.
            .where(in_op, ProjetoAnv.is_sim.is_(False))
        )
    ) or 0

    # As métricas específicas vivem em três tabelas filhas 1:N distintas.
    # Cada uma é agregada em consulta própria: juntá-las multiplicaria os
    # resultados quando uma etapa tiver, por exemplo, PQD e lançamentos.
    pqd = await session.scalar(
        select(sql_func.coalesce(sql_func.sum(PqdEtapa.qtd), 0)).where(
            PqdEtapa.etapa_id.in_(etapa_ids)
        )
    )
    comb_transf = await session.scalar(
        select(
            sql_func.coalesce(sql_func.sum(REVOEtapa.comb_transf), 0)
        ).where(REVOEtapa.etapa_id.in_(etapa_ids))
    )
    lancamentos = (
        await session.execute(
            select(
                sql_func
                .count()
                .filter(
                    HeavyCDS.tipo == 'heavy',
                    HeavyCDS.peso > 0,
                )
                .label('heavy_qtd'),
                sql_func
                .count()
                .filter(
                    HeavyCDS.tipo == 'cds',
                    HeavyCDS.peso > 0,
                )
                .label('cds_qtd'),
                sql_func.coalesce(sql_func.sum(HeavyCDS.peso), 0).label(
                    'peso_lancado'
                ),
            ).where(HeavyCDS.etapa_id.in_(etapa_ids))
        )
    ).one()

    kpis = OperacaoKpis(
        horas=kpi[0],
        etapas=kpi[1],
        anv=kpi[2],
        pax=kpi[3],
        carga=kpi[4],
        comb=kpi[5],
        # `lub` é Numeric(5,1), então o driver devolve Decimal. O Pydantic
        # coage sozinho num campo `float`; o cast explícito é para o valor
        # entrar no schema já como float, sem depender dessa coerção.
        lub=float(kpi[6]),
        missoes=kpi[7],
        modelos=modelos,
        pqd=pqd or 0,
        comb_transf=comb_transf or 0,
        heavy_qtd=lancamentos.heavy_qtd,
        cds_qtd=lancamentos.cds_qtd,
        peso_lancado=lancamentos.peso_lancado,
    )

    # Esforço aéreo
    esf_rows = await session.execute(
        select(
            OIEtapa.esf_aer_id,
            EsforcoAereo.descricao,
            sql_func.count(distinct(OIEtapa.etapa_id)),
            sql_func.coalesce(sql_func.sum(OIEtapa.tvoo), 0),
        )
        .join(EsforcoAereo, EsforcoAereo.id == OIEtapa.esf_aer_id)
        .where(OIEtapa.etapa_id.in_(etapa_ids))
        .group_by(OIEtapa.esf_aer_id, EsforcoAereo.descricao)
        .order_by(sql_func.sum(OIEtapa.tvoo).desc())
    )
    esforco_rows = [
        EsforcoRow(esf_aer_id=r[0], descricao=r[1], etapas=r[2], horas=r[3])
        for r in esf_rows.all()
    ]
    esforco = EsforcoBloco(
        rows=esforco_rows,
        total_etapas=sum(r.etapas for r in esforco_rows),
        total_horas=sum(r.horas for r in esforco_rows),
    )

    sebo = sebo_funcoes = None
    if await has_org_permission(
        user, session, active_org, 'ops.operacoes.sebo', 'view'
    ):
        sebo, sebo_funcoes = await _sebo(session, in_op)

    detail = OperacaoDetail(
        id=op.id,
        numero=op.numero,
        nome=op.nome,
        tipo=op.tipo,
        status=op.status,
        documento_referencia=op.documento_referencia,
        cidade=CidadeMini.model_validate(op.cidade) if op.cidade else None,
        data_inicio=op.data_inicio,
        data_fim=op.data_fim,
        dias=_dias(op.data_inicio, op.data_fim),
        obs=op.obs,
        valor_diarias=op.valor_diarias,
        redop_referencia=op.redop_referencia,
        created_at=op.created_at,
        kpis=kpis,
        esforco=esforco,
        sebo=sebo,
        sebo_funcoes=sebo_funcoes,
    )
    return success_response(data=detail)


# --------------------------------------------------------------------------- #
# Editar / excluir
# --------------------------------------------------------------------------- #
@router.put(
    '/{op_id}',
    summary='Atualizar operação',
    response_model=ApiResponse[None],
    responses={
        HTTPStatus.BAD_REQUEST: {
            'model': ApiErrorResponse,
            'description': (
                'Término antes do início, cidade inválida ou '
                'etapa associada que ficaria fora do período.'
            ),
        },
        HTTPStatus.NOT_FOUND: {
            'model': ApiErrorResponse,
            'description': 'Operação inexistente ou de outra organização.',
        },
        HTTPStatus.CONFLICT: {
            'model': ApiErrorResponse,
            'description': 'Já existe operação com esse nome na unidade.',
        },
    },
)
async def update_operacao(
    op_id: int,
    payload: OperacaoUpdate,
    session: Session,
    active_org: ActiveOrg,
    user: Annotated[User, UpdateOper],
):
    """Altera só os campos enviados; exige `ops.operacoes.update`.

    É também por aqui que se grava a hora de referência do REDOP. Nulo limpa
    os campos opcionais e é recusado nos demais.
    """
    op = await _get_op(session, op_id, active_org)
    changes = payload.model_dump(exclude_unset=True)

    nova_ini = changes.get('data_inicio', op.data_inicio)
    nova_fim = changes.get('data_fim', op.data_fim)
    if nova_fim < nova_ini:
        raise HTTPException(
            status_code=HTTPStatus.BAD_REQUEST,
            detail='O término deve ser igual ou posterior ao início',
        )
    # Encurtar o período não pode deixar etapa associada fora dele
    # (mesmo contrato imposto nas candidatas e no associar).
    if (nova_ini, nova_fim) != (op.data_inicio, op.data_fim):
        fora = await session.scalar(
            select(sql_func.count())
            .select_from(Etapa)
            .where(
                Etapa.id.in_(_etapa_ids_subq(op.id)),
                ~Etapa.data.between(nova_ini, nova_fim),
            )
        )
        if fora:
            raise HTTPException(
                status_code=HTTPStatus.BAD_REQUEST,
                detail=(
                    f'{fora} etapa(s) associada(s) ficariam fora do novo '
                    'período; desassocie-as antes de alterar as datas'
                ),
            )

    before: dict = {}
    after: dict = {}
    for key, value in changes.items():
        old = getattr(op, key)
        if old != value:
            # Data, hora e valor não cabem em JSON.
            before[key] = (
                old if isinstance(old, str | int | None) else str(old)
            )
            after[key] = (
                value if isinstance(value, str | int | None) else str(value)
            )
            setattr(op, key, value)

    try:
        await session.commit()
    except IntegrityError as exc:
        await session.rollback()
        raise _erro_operacao(exc) from exc

    await log_user_action(
        session=session,
        user_id=user.id,
        action='patch',
        resource='ops.operacoes',
        resource_id=op.id,
        before=before,
        after=after,
    )
    await session.commit()
    return success_response(message='Operação atualizada')


@router.delete(
    '/{op_id}',
    summary='Excluir operação, mantendo as etapas',
    response_model=ApiResponse[None],
)
async def delete_operacao(
    op_id: int,
    session: Session,
    active_org: ActiveOrg,
    user: Annotated[User, DeleteOper],
):
    op = await _get_op(session, op_id, active_org)
    # Hard delete: o ON DELETE CASCADE remove vínculos de etapa e o
    # pessoal; os registros de voo (etapas) são preservados.
    await session.delete(op)
    await log_user_action(
        session=session,
        user_id=user.id,
        action='delete',
        resource='ops.operacoes',
        resource_id=op.id,
    )
    await session.commit()
    return success_response(message='Operação excluída')


# --------------------------------------------------------------------------- #
# Etapas associadas
# --------------------------------------------------------------------------- #
@router.get(
    '/{op_id}/etapas',
    summary='Listar etapas associadas a uma operação',
    response_model=ApiResponse[list[OperacaoEtapaRow]],
    dependencies=[ViewOper],
)
async def list_etapas(op_id: int, session: Session, active_org: ActiveOrg):
    op = await _get_op(session, op_id, active_org)
    etapas = (
        await session.scalars(
            select(Etapa)
            .join(OperacaoEtapa, OperacaoEtapa.etapa_id == Etapa.id)
            .where(OperacaoEtapa.operacao_id == op.id)
            .order_by(Etapa.data, Etapa.id)
        )
    ).all()
    if not etapas:
        return success_response(data=[])

    ids = [e.id for e in etapas]

    esf_map: dict[int, list[str]] = defaultdict(list)
    esf_rows = await session.execute(
        select(OIEtapa.etapa_id, EsforcoAereo.descricao)
        .join(EsforcoAereo, EsforcoAereo.id == OIEtapa.esf_aer_id)
        .where(OIEtapa.etapa_id.in_(ids))
    )
    for etapa_id, desc in esf_rows.all():
        esf_map[etapa_id].append(desc)

    rows = [
        OperacaoEtapaRow(
            id=e.id,
            data=e.data,
            origem=e.origem,
            destino=e.destino,
            anv=e.anv,
            esforco=', '.join(esf_map.get(e.id, [])) or None,
            tvoo=e.tvoo,
            dep=e.dep,
            arr=e.arr,
            pax=e.pax,
            carga=e.carga,
            comb=e.comb,
            lub=float(e.lub) if e.lub is not None else None,
        )
        for e in etapas
    ]
    return success_response(data=rows)


@router.get(
    '/{op_id}/candidatas',
    summary='Listar etapas do período ainda fora da operação',
    response_model=ApiResponse[list[EtapaCandidata]],
    dependencies=[CreateEtapaOper],
    responses={
        HTTPStatus.NOT_FOUND: {
            'model': ApiErrorResponse,
            'description': 'Operação inexistente ou de outra organização.',
        },
    },
)
async def list_candidatas(op_id: int, session: Session, active_org: ActiveOrg):
    """Etapas da organização ativa que podem ser associadas à operação.

    Exige `ops.operacoes.etapas.create`, a mesma permissão de associar. Traz
    também as que já estão em outra operação, com `bloqueada`.
    """
    op = await _get_op(session, op_id, active_org)
    # Só etapas de missões da org ativa (escopo via missão, já que
    # Etapa não tem `uae` próprio): evita listar voos de outra unidade.
    rows = await session.execute(
        select(Etapa, OperacaoEtapa.operacao_id)
        .join(Missao, Missao.id == Etapa.missao_id)
        .outerjoin(OperacaoEtapa, OperacaoEtapa.etapa_id == Etapa.id)
        .where(
            Missao.uae == active_org,
            Etapa.data.between(op.data_inicio, op.data_fim),
            or_(
                OperacaoEtapa.operacao_id.is_(None),
                OperacaoEtapa.operacao_id != op.id,
            ),
        )
        .order_by(Etapa.data, Etapa.id)
    )

    cands = [
        EtapaCandidata(
            id=e.id,
            data=e.data,
            origem=e.origem,
            destino=e.destino,
            anv=e.anv,
            missao_id=e.missao_id,
            tvoo=e.tvoo,
            dep=e.dep,
            arr=e.arr,
            bloqueada=cur_op is not None,
            operacao_atual=cur_op,
        )
        for e, cur_op in rows.all()
    ]
    return success_response(data=cands)


@router.post(
    '/{op_id}/etapas',
    summary='Associar etapas a uma operação',
    response_model=ApiResponse[AssociarResult],
)
async def associar_etapas(
    op_id: int,
    payload: AssociarEtapas,
    session: Session,
    active_org: ActiveOrg,
    user: Annotated[User, CreateEtapaOper],
):
    op = await _get_op(session, op_id, active_org)

    # Apenas etapas existentes, de missões da org ativa (bloqueia voos
    # de outra unidade — escopo herdado da missão) e dentro do período
    # da operação (mesmo contrato das candidatas).
    validos = set(
        (
            await session.scalars(
                select(Etapa.id)
                .join(Missao, Missao.id == Etapa.missao_id)
                .where(
                    Etapa.id.in_(payload.etapa_ids),
                    Missao.uae == active_org,
                    Etapa.data.between(op.data_inicio, op.data_fim),
                )
            )
        ).all()
    )
    # Vínculos já existentes (1:N — etapa_id é PK em operacao_etapa)
    existentes = {
        row.etapa_id: row.operacao_id
        for row in (
            await session.scalars(
                select(OperacaoEtapa).where(
                    OperacaoEtapa.etapa_id.in_(payload.etapa_ids)
                )
            )
        ).all()
    }

    associadas = 0
    bloqueadas: list[int] = []
    for eid in payload.etapa_ids:
        if eid not in validos:
            continue
        atual = existentes.get(eid)
        if atual == op.id:
            continue
        if atual is not None:
            bloqueadas.append(eid)
            continue
        session.add(OperacaoEtapa(etapa_id=eid, operacao_id=op.id))
        associadas += 1

    await log_user_action(
        session=session,
        user_id=user.id,
        action='patch',
        resource='ops.operacoes',
        resource_id=op.id,
        after={'associadas': associadas, 'bloqueadas': bloqueadas},
    )
    try:
        await session.commit()
    except IntegrityError as exc:
        # Corrida: outra requisição associou a mesma etapa entre o
        # check e o INSERT (a PK etapa_id garante a consistência).
        await session.rollback()
        raise HTTPException(
            status_code=HTTPStatus.CONFLICT,
            detail=(
                'Alguma etapa acabou de ser associada a outra operação; '
                'recarregue a lista e tente novamente'
            ),
        ) from exc
    return success_response(
        data=AssociarResult(associadas=associadas, bloqueadas=bloqueadas),
        message=f'{associadas} etapa(s) associada(s)',
    )


@router.delete(
    '/{op_id}/etapas/{etapa_id}',
    summary='Desassociar etapa de uma operação',
    response_model=ApiResponse[None],
)
async def desassociar_etapa(
    op_id: int,
    etapa_id: int,
    session: Session,
    active_org: ActiveOrg,
    user: Annotated[User, DeleteEtapaOper],
):
    op = await _get_op(session, op_id, active_org)
    result = await session.execute(
        delete(OperacaoEtapa).where(
            OperacaoEtapa.etapa_id == etapa_id,
            OperacaoEtapa.operacao_id == op.id,
        )
    )
    if result.rowcount == 0:
        raise HTTPException(
            status_code=HTTPStatus.NOT_FOUND,
            detail='Etapa não associada a esta operação',
        )
    await log_user_action(
        session=session,
        user_id=user.id,
        action='patch',
        resource='ops.operacoes',
        resource_id=op.id,
        before={'etapa_desassociada': etapa_id},
    )
    await session.commit()
    return success_response(message='Etapa desassociada')


# --------------------------------------------------------------------------- #
# Pessoal envolvido
# --------------------------------------------------------------------------- #
@router.get(
    '/{op_id}/pessoal',
    summary='Listar militares de uma operação e seus períodos',
    response_model=ApiResponse[list[OperacaoPessoalOut]],
    dependencies=[ViewMilitarOper],
    responses={
        HTTPStatus.NOT_FOUND: {
            'model': ApiErrorResponse,
            'description': 'Operação inexistente ou de outra organização.',
        },
    },
)
async def list_pessoal(op_id: int, session: Session, active_org: ActiveOrg):
    """Efetivo da operação, um item por período, pela data de ingresso.

    Exige `ops.operacoes.militar.view`: a resposta traz dados pessoais.
    """
    op = await _get_op(session, op_id, active_org)
    pessoal = (
        await session.scalars(
            select(OperacaoPessoal)
            .where(OperacaoPessoal.operacao_id == op.id)
            .order_by(OperacaoPessoal.data_ingresso, OperacaoPessoal.id)
        )
    ).all()
    return success_response(data=[_pessoal_out(p) for p in pessoal])


def _erro_pessoal(exc: IntegrityError) -> HTTPException:
    msg = str(exc.orig)
    if 'user_id' in msg:
        return HTTPException(
            status_code=HTTPStatus.BAD_REQUEST,
            detail='Usuário inválido',
        )
    return HTTPException(
        status_code=HTTPStatus.CONFLICT,
        detail='Conflito ao salvar o militar; tente novamente',
    )


async def _exigir_da_unidade(
    session: AsyncSession, user_ids: list[int], active_org: str
) -> None:
    """Mesma resposta para militar inexistente: não revela o de outra org."""
    achados = await session.scalar(
        select(sql_func.count(User.id)).where(
            User.id.in_(user_ids), User.unidade == active_org
        )
    )
    if achados != len(user_ids):
        raise HTTPException(
            status_code=HTTPStatus.BAD_REQUEST,
            detail='Usuário inválido',
        )


async def _periodo_cruzado(
    session: AsyncSession,
    op_id: int,
    user_ids: list[int],
    periodo: PeriodoPessoal,
    *,
    ignorar_id: int | None = None,
) -> OperacaoPessoal | None:
    """Período já gravado que cruza o pedido; do militar mais antigo."""
    query = (
        select(OperacaoPessoal)
        .join(User, User.id == OperacaoPessoal.user_id)
        .where(
            OperacaoPessoal.operacao_id == op_id,
            OperacaoPessoal.user_id.in_(user_ids),
            OperacaoPessoal.data_ingresso <= periodo.data_regresso,
            periodo.data_ingresso <= OperacaoPessoal.data_regresso,
        )
        .order_by(User.antiguidade, OperacaoPessoal.data_ingresso)
        .limit(1)
    )
    if ignorar_id is not None:
        query = query.where(OperacaoPessoal.id != ignorar_id)
    return await session.scalar(query)


def _datas(p: OperacaoPessoal) -> str:
    return f'{p.data_ingresso:%d/%m/%Y} e {p.data_regresso:%d/%m/%Y}'


@router.get(
    '/{op_id}/pessoal/faltantes',
    summary='Listar quem voou na operação e não está no efetivo',
    response_model=ApiResponse[list[PessoalFaltante]],
    dependencies=[CreateMilitarOper],
    responses={
        HTTPStatus.NOT_FOUND: {
            'model': ApiErrorResponse,
            'description': 'Operação inexistente ou de outra organização.',
        },
    },
)
async def list_pessoal_faltantes(
    op_id: int, session: Session, active_org: ActiveOrg
):
    """Militares na tripulação de alguma etapa da operação sem nenhum período
    nela, um item por militar, por antiguidade.

    Use antes de associar vários de uma vez. Só traz quem é da organização
    ativa, porque os demais não podem ser associados; inclui inativos.
    Exige `ops.operacoes.militar.create`.
    """
    op = await _get_op(session, op_id, active_org)
    rows = await session.execute(
        select(
            User.id.label('user_id'),
            User.p_g,
            User.nome_guerra,
            sql_func.min(Etapa.data).label('primeiro_voo'),
            sql_func.max(Etapa.data).label('ultimo_voo'),
        )
        .select_from(OperacaoEtapa)
        .join(Etapa, Etapa.id == OperacaoEtapa.etapa_id)
        .join(TripEtapa, TripEtapa.etapa_id == Etapa.id)
        .join(Tripulante, Tripulante.id == TripEtapa.trip_id)
        .join(User, User.id == Tripulante.user_id)
        .where(
            OperacaoEtapa.operacao_id == op.id,
            User.unidade == active_org,
            User.id.not_in(
                select(OperacaoPessoal.user_id).where(
                    OperacaoPessoal.operacao_id == op.id
                )
            ),
        )
        .group_by(User.id)
        .order_by(User.antiguidade)
    )
    return success_response(
        data=[PessoalFaltante(**row._mapping) for row in rows]
    )


@router.post(
    '/{op_id}/pessoal/lote',
    summary='Adicionar vários militares a uma operação no mesmo período',
    status_code=HTTPStatus.CREATED,
    response_model=ApiResponse[PessoalLoteResult],
    responses={
        HTTPStatus.BAD_REQUEST: {
            'model': ApiErrorResponse,
            'description': 'Militar inexistente ou de outra organização.',
        },
        HTTPStatus.NOT_FOUND: {
            'model': ApiErrorResponse,
            'description': 'Operação inexistente ou de outra organização.',
        },
        HTTPStatus.CONFLICT: {
            'model': ApiErrorResponse,
            'description': (
                'Algum militar já tem período nesta operação que cruza este.'
            ),
        },
    },
)
async def add_pessoal_lote(
    op_id: int,
    payload: OperacaoPessoalLote,
    session: Session,
    active_org: ActiveOrg,
    user: Annotated[User, CreateMilitarOper],
):
    """Associa até 200 militares da organização ativa à operação, todos com a
    mesma função, situação e período.

    Tudo ou nada: se um for recusado, nenhum entra. Exige
    `ops.operacoes.militar.create`.
    """
    op = await _get_op(session, op_id, active_org, travar=True)
    await _exigir_da_unidade(session, payload.user_ids, active_org)
    conflito = await _periodo_cruzado(
        session, op.id, payload.user_ids, payload
    )
    if conflito:
        militar = conflito.user
        raise HTTPException(
            status_code=HTTPStatus.CONFLICT,
            detail=(
                f'{militar.p_g.upper()} {militar.nome_guerra.title()} já tem '
                f'um período nesta operação entre {_datas(conflito)}'
            ),
        )
    session.add_all([
        OperacaoPessoal(
            operacao_id=op.id,
            user_id=user_id,
            func=payload.func,
            sit=payload.sit,
            data_ingresso=payload.data_ingresso,
            data_regresso=payload.data_regresso,
        )
        for user_id in payload.user_ids
    ])
    await log_user_action(
        session=session,
        user_id=user.id,
        action='create',
        resource='ops.operacoes',
        resource_id=op.id,
        after={'pessoal_add': payload.user_ids},
    )
    try:
        await session.commit()
    except IntegrityError as exc:
        await session.rollback()
        raise _erro_pessoal(exc) from exc
    return success_response(
        data=PessoalLoteResult(adicionados=len(payload.user_ids)),
        message='Militares adicionados',
    )


@router.post(
    '/{op_id}/pessoal',
    summary='Adicionar período de um militar a uma operação',
    status_code=HTTPStatus.CREATED,
    response_model=ApiResponse[OperacaoPessoalOut],
    responses={
        HTTPStatus.BAD_REQUEST: {
            'model': ApiErrorResponse,
            'description': 'Militar inexistente ou de outra organização.',
        },
        HTTPStatus.NOT_FOUND: {
            'model': ApiErrorResponse,
            'description': 'Operação inexistente ou de outra organização.',
        },
        HTTPStatus.CONFLICT: {
            'model': ApiErrorResponse,
            'description': (
                'O militar já tem período nesta operação que cruza este.'
            ),
        },
    },
)
async def add_pessoal(
    op_id: int,
    payload: OperacaoPessoalIn,
    session: Session,
    active_org: ActiveOrg,
    user: Annotated[User, CreateMilitarOper],
):
    """Associa um militar da organização ativa à operação, num período.

    Exige `ops.operacoes.militar.create`. O mesmo militar pode ter vários
    períodos, desde que não se cruzem.
    """
    op = await _get_op(session, op_id, active_org, travar=True)
    await _exigir_da_unidade(session, [payload.user_id], active_org)
    conflito = await _periodo_cruzado(
        session, op.id, [payload.user_id], payload
    )
    if conflito:
        raise HTTPException(
            status_code=HTTPStatus.CONFLICT,
            detail=(
                'O militar já tem um período nesta operação entre '
                f'{_datas(conflito)}'
            ),
        )
    pessoa = OperacaoPessoal(
        operacao_id=op.id,
        user_id=payload.user_id,
        func=payload.func,
        sit=payload.sit,
        data_ingresso=payload.data_ingresso,
        data_regresso=payload.data_regresso,
    )
    session.add(pessoa)
    try:
        await session.commit()
    except IntegrityError as exc:
        await session.rollback()
        raise _erro_pessoal(exc) from exc
    await session.refresh(pessoa, ['user'])
    await log_user_action(
        session=session,
        user_id=user.id,
        action='create',
        resource='ops.operacoes',
        resource_id=op.id,
        after={'pessoal_add': payload.user_id},
    )
    await session.commit()
    return success_response(
        data=_pessoal_out(pessoa), message='Pessoa adicionada'
    )


@router.put(
    '/{op_id}/pessoal/{pessoal_id}',
    summary='Atualizar período de um militar em uma operação',
    response_model=ApiResponse[None],
    responses={
        HTTPStatus.BAD_REQUEST: {
            'model': ApiErrorResponse,
            'description': 'Militar inexistente ou de outra organização.',
        },
        HTTPStatus.NOT_FOUND: {
            'model': ApiErrorResponse,
            'description': (
                'Operação inexistente ou de outra organização, '
                'ou período que não é dela.'
            ),
        },
        HTTPStatus.CONFLICT: {
            'model': ApiErrorResponse,
            'description': (
                'O militar já tem período nesta operação que cruza este.'
            ),
        },
    },
)
async def update_pessoal(
    op_id: int,
    pessoal_id: int,
    payload: OperacaoPessoalIn,
    session: Session,
    active_org: ActiveOrg,
    user: Annotated[User, UpdateMilitarOper],
):
    """Substitui os dados do período; exige `ops.operacoes.militar.update`.

    Trocar o militar só por outro da organização ativa. Quem já estava e foi
    transferido de unidade continua editável.
    """
    op = await _get_op(session, op_id, active_org, travar=True)
    pessoa = await session.scalar(
        select(OperacaoPessoal).where(
            OperacaoPessoal.id == pessoal_id,
            OperacaoPessoal.operacao_id == op.id,
        )
    )
    if not pessoa:
        raise HTTPException(
            status_code=HTTPStatus.NOT_FOUND,
            detail='Pessoa não encontrada nesta operação',
        )
    # Só na troca: quem já estava e foi transferido continua editável.
    if payload.user_id != pessoa.user_id:
        await _exigir_da_unidade(session, [payload.user_id], active_org)
    conflito = await _periodo_cruzado(
        session, op.id, [payload.user_id], payload, ignorar_id=pessoa.id
    )
    if conflito:
        raise HTTPException(
            status_code=HTTPStatus.CONFLICT,
            detail=(
                'O militar já tem um período nesta operação entre '
                f'{_datas(conflito)}'
            ),
        )
    pessoa.user_id = payload.user_id
    pessoa.func = payload.func
    pessoa.sit = payload.sit
    pessoa.data_ingresso = payload.data_ingresso
    pessoa.data_regresso = payload.data_regresso
    await log_user_action(
        session=session,
        user_id=user.id,
        action='patch',
        resource='ops.operacoes',
        resource_id=op.id,
        after={'pessoal_update': pessoal_id},
    )
    try:
        await session.commit()
    except IntegrityError as exc:
        await session.rollback()
        raise _erro_pessoal(exc) from exc
    return success_response(message='Pessoa atualizada')


@router.delete(
    '/{op_id}/pessoal/{pessoal_id}',
    summary='Remover período de um militar de uma operação',
    response_model=ApiResponse[None],
)
async def remove_pessoal(
    op_id: int,
    pessoal_id: int,
    session: Session,
    active_org: ActiveOrg,
    user: Annotated[User, DeleteMilitarOper],
):
    op = await _get_op(session, op_id, active_org)
    pessoa = await session.scalar(
        select(OperacaoPessoal).where(
            OperacaoPessoal.id == pessoal_id,
            OperacaoPessoal.operacao_id == op.id,
        )
    )
    if not pessoa:
        raise HTTPException(
            status_code=HTTPStatus.NOT_FOUND,
            detail='Pessoa não encontrada nesta operação',
        )
    await session.delete(pessoa)
    await log_user_action(
        session=session,
        user_id=user.id,
        action='delete',
        resource='ops.operacoes',
        resource_id=op.id,
        before={'pessoal_remove': pessoal_id},
    )
    await session.commit()
    return success_response(message='Pessoa removida')
