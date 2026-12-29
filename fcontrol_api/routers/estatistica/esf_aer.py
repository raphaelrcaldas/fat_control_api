from datetime import datetime, timezone
from http import HTTPStatus
from typing import Annotated
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, Query
from sqlalchemy import case, extract, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from fcontrol_api.database import get_session
from fcontrol_api.models.estatistica.esf_aer import (
    EsfAerAloc,
    EsfAerAlocHist,
    EsforcoAereo,
)
from fcontrol_api.models.estatistica.etapa import Etapa, Missao, OIEtapa
from fcontrol_api.models.shared.tenant import Tenant
from fcontrol_api.schemas.estatistica.esf_aer import (
    EsfAerDiffRow,
    EsfAerHistorico,
    EsfAerImportResponse,
    EsfAerItem,
    EsfAerResumoItem,
    EsfAerResumoResponse,
    EsfAerUpdateRequest,
    HistPoint,
    HistPrograma,
    HistTotal,
)
from fcontrol_api.schemas.response import ApiResponse
from fcontrol_api.security import ActiveOrg, permission_checker
from fcontrol_api.utils.responses import success_response

Session = Annotated[AsyncSession, Depends(get_session)]
AnoRef = Annotated[int, Query(ge=2020, le=9999)]
Simulador = Annotated[bool, Query()]
FUSO_LOCAL = ZoneInfo('America/Sao_Paulo')

router = APIRouter(prefix='/esfaer', tags=['estatistica'])

# Esforço aéreo só tem leitura e ajuste de alocação — não há create.
ViewEsfAer = Depends(permission_checker('estatistica.esf_aer', 'view'))
UpdateEsfAer = Depends(permission_checker('estatistica.esf_aer', 'update'))


def _meses_kwargs(meses: list[int]) -> dict[str, int]:
    """Mapeia lista de 12 valores para kwargs m1..m12."""
    return {f'm{i + 1}': meses[i] for i in range(12)}


# Sem gate de propósito (só login): catálogo global de nomes lido por telas
# fora do ESFAER (filtro e editor de Etapas, Simulador).
@router.get(
    '/list',
    summary='Listar itens do catálogo de esforço aéreo',
    status_code=HTTPStatus.OK,
    response_model=ApiResponse[list[EsfAerItem]],
)
async def list_esf_aer_items(session: Session):
    """Lista todos os itens de Esforco Aereo para selects."""
    result = await session.execute(
        select(EsforcoAereo.id, EsforcoAereo.descricao).order_by(
            EsforcoAereo.descricao
        )
    )
    rows = result.all()
    return success_response(
        data=[EsfAerItem(id=row.id, descricao=row.descricao) for row in rows]
    )


@router.get(
    '/',
    summary='Obter resumo anual do esforço aéreo',
    status_code=HTTPStatus.OK,
    response_model=ApiResponse[EsfAerResumoResponse],
    dependencies=[ViewEsfAer],
)
async def get_esf_aer_resumo(
    session: Session,
    active_org: ActiveOrg,
    ano_ref: AnoRef,
    simulador: Simulador = True,
):
    """Resumo de Esforco Aereo do ano para a unidade ativa.

    Quando `simulador` e False, os programas de simulador (descricao contendo
    'SML') sao excluidos tanto dos itens quanto dos totais. Todo o calculo —
    inclusive a subtracao das horas do simulador — e feito aqui; o frontend
    apenas exibe o resultado.
    """
    # Subquery: OIEtapa filtrada por ano e pela unidade ativa (via Missao).
    oi_sub = (
        select(
            OIEtapa.esf_aer_id,
            OIEtapa.tvoo,
            extract('month', Etapa.data).label('mes'),
        )
        .join(Etapa, Etapa.id == OIEtapa.etapa_id)
        .join(Missao, Missao.id == Etapa.missao_id)
        .where(
            extract('year', Etapa.data) == ano_ref,
            Missao.uae == active_org,
        )
        .subquery('oi_ano')
    )

    voado_cols = [
        func.coalesce(
            func.sum(
                case(
                    (oi_sub.c.mes == m, oi_sub.c.tvoo),
                    else_=0,
                )
            ),
            0,
        ).label(f'm{m}')
        for m in range(1, 13)
    ]
    sagem_cols = [
        func.coalesce(getattr(EsfAerAloc, f'm{i}'), 0).label(f'sagem_m{i}')
        for i in range(1, 13)
    ]
    sagem_total = func.coalesce(EsfAerAloc.m1, 0)
    for i in range(2, 13):
        sagem_total += func.coalesce(getattr(EsfAerAloc, f'm{i}'), 0)

    query = (
        select(
            EsforcoAereo.id,
            EsforcoAereo.descricao,
            EsforcoAereo.grupo,
            EsforcoAereo.prog,
            EsforcoAereo.sub_prog,
            EsforcoAereo.aplicacao,
            func.coalesce(EsfAerAloc.alocado, 0).label('alocado'),
            func.coalesce(func.sum(oi_sub.c.tvoo), 0).label('voado'),
            *voado_cols,
            *sagem_cols,
        )
        .outerjoin(
            EsfAerAloc,
            (EsfAerAloc.esfaer_id == EsforcoAereo.id)
            & (EsfAerAloc.ano_ref == ano_ref)
            & (EsfAerAloc.uae == active_org),
        )
        .outerjoin(
            oi_sub,
            oi_sub.c.esf_aer_id == EsforcoAereo.id,
        )
    )

    if not simulador:
        query = query.where(EsforcoAereo.descricao.notlike('%SML%'))

    query = (
        query
        .group_by(
            EsforcoAereo.id,
            EsforcoAereo.descricao,
            EsforcoAereo.grupo,
            EsforcoAereo.prog,
            EsforcoAereo.sub_prog,
            EsforcoAereo.aplicacao,
            EsfAerAloc.alocado,
            *[getattr(EsfAerAloc, f'm{i}') for i in range(1, 13)],
        )
        .having(
            or_(
                func.coalesce(EsfAerAloc.alocado, 0) > 0,
                func.coalesce(func.sum(oi_sub.c.tvoo), 0) > 0,
                sagem_total > 0,
            )
        )
        .order_by(EsforcoAereo.descricao)
    )

    result = await session.execute(query)
    rows = result.all()

    items = []
    total_alocado = 0
    total_voado = 0
    total_meses_voados = [0] * 12
    total_meses_sagem = [0] * 12

    for row in rows:
        alocado = row.alocado
        voado = row.voado
        meses_voados = [getattr(row, f'm{m}') for m in range(1, 13)]
        meses_sagem = [getattr(row, f'sagem_m{m}') for m in range(1, 13)]

        items.append(
            EsfAerResumoItem(
                id=row.id,
                descricao=row.descricao,
                nome=row.aplicacao or row.sub_prog or row.prog,
                grupo=row.grupo,
                alocado=alocado,
                voado=voado,
                saldo=alocado - voado,
                meses_sagem=meses_sagem,
                meses_voados=meses_voados,
            )
        )

        total_alocado += alocado
        total_voado += voado
        for i in range(12):
            total_meses_voados[i] += meses_voados[i]
            total_meses_sagem[i] += meses_sagem[i]

    return success_response(
        data=EsfAerResumoResponse(
            items=items,
            total_alocado=total_alocado,
            total_voado=total_voado,
            total_saldo=total_alocado - total_voado,
            total_meses_sagem=total_meses_sagem,
            total_meses_voados=total_meses_voados,
        )
    )


def _timeline_points(
    hists: list[EsfAerAlocHist],
    alocado: int,
    ano_ref: int,
) -> tuple[list[tuple[str, int]], int]:
    """Reconstroi a timeline diaria (data ISO, valor vigente) de uma aloc.

    Devolve os pontos e o valor inicial. O historico guarda o valor ANTERIOR
    a cada mudanca; o valor apos a mudanca `h_i` e `h_{i+1}.aloc_hist` (ou
    `alocado` apos a ultima).

    Mudancas anteriores a 1o/jan (ano importado antes de comecar) viram o
    valor inicial; as posteriores a 31/dez mantem a data real. Dia que
    termina no mesmo valor de antes nao e revisao e sai da linha.

    Valor inicial nao-nulo ancora em 1o/jan (a criacao sempre grava 0); na
    data do 1o registro ele seria sobrescrito pela propria mudanca. Sem
    ponto nenhum, o valor vigente tambem ancora em 1o/jan, para o programa
    aparecer no grafico.
    """
    inicio_ano = f'{ano_ref}-01-01'
    inicial = hists[0].aloc_hist if hists else alocado
    dias: dict[str, int] = {}
    for i, hist in enumerate(hists):
        data_local = (
            hist.timestamp
            .replace(tzinfo=timezone.utc)
            .astimezone(FUSO_LOCAL)
            .date()
            .isoformat()
        )
        novo = hists[i + 1].aloc_hist if i + 1 < len(hists) else alocado
        if data_local < inicio_ano:
            inicial = novo
        else:
            dias[data_local] = novo

    if inicial > 0:
        dias.setdefault(inicio_ano, inicial)

    points: list[tuple[str, int]] = []
    anterior = inicial
    for data, valor in sorted(dias.items()):
        if valor != anterior or data == inicio_ano:
            points.append((data, valor))
            anterior = valor
    return points or [(inicio_ano, alocado)], inicial


def _to_hist_points(
    points: list[tuple[str, int]],
    valor_inicial: int,
) -> list[HistPoint]:
    """Converte pares (data, valor) em HistPoint com deltas sequenciais."""
    timeline: list[HistPoint] = []
    prev = valor_inicial
    for data, valor in points:
        timeline.append(
            HistPoint(data=data, alocado=valor, delta=valor - prev)
        )
        prev = valor
    return timeline


@router.get(
    '/historico',
    summary='Obter histórico anual de alocação do esforço aéreo',
    status_code=HTTPStatus.OK,
    response_model=ApiResponse[EsfAerHistorico],
    dependencies=[ViewEsfAer],
)
async def get_esf_aer_historico(
    session: Session,
    active_org: ActiveOrg,
    ano_ref: AnoRef,
):
    """Historico de mudancas de alocacao de Esforco Aereo no ano.

    Reconstroi, a partir do historico (`EsfAerAlocHist`), a evolucao do
    valor alocado de cada programa (step-function) e a serie agregada
    (carry-forward) de todos os programas da org ativa. Programas de
    simulador (descricao contendo 'SML') ficam de fora, tanto da lista
    quanto do total.
    """
    aloc_result = await session.execute(
        select(
            EsfAerAloc.id,
            EsfAerAloc.esfaer_id,
            EsfAerAloc.alocado,
            EsforcoAereo.descricao,
            EsforcoAereo.grupo,
            EsforcoAereo.prog,
            EsforcoAereo.sub_prog,
            EsforcoAereo.aplicacao,
        )
        .join(EsforcoAereo, EsforcoAereo.id == EsfAerAloc.esfaer_id)
        .where(
            EsfAerAloc.ano_ref == ano_ref,
            EsfAerAloc.uae == active_org,
            EsforcoAereo.descricao.notlike('%SML%'),
        )
        .order_by(EsforcoAereo.descricao)
    )
    alocs = aloc_result.all()

    hists_by_aloc: dict[int, list[EsfAerAlocHist]] = {}
    if alocs:
        hist_result = await session.execute(
            select(EsfAerAlocHist)
            .where(EsfAerAlocHist.esf_aer_aloc_id.in_([a.id for a in alocs]))
            .order_by(EsfAerAlocHist.timestamp, EsfAerAlocHist.id)
        )
        for hist in hist_result.scalars().all():
            hists_by_aloc.setdefault(hist.esf_aer_aloc_id, []).append(hist)

    programas: list[HistPrograma] = []
    # Por programa: (pontos diarios, valor inicial) para a serie do total.
    series: list[tuple[list[tuple[str, int]], int]] = []
    all_dates: set[str] = set()

    for aloc in alocs:
        points, inicial = _timeline_points(
            hists_by_aloc.get(aloc.id, []), aloc.alocado, ano_ref
        )

        programas.append(
            HistPrograma(
                esfaer_id=aloc.esfaer_id,
                descricao=aloc.descricao,
                nome=aloc.aplicacao or aloc.sub_prog or aloc.prog,
                grupo=aloc.grupo,
                atual=aloc.alocado,
                timeline=_to_hist_points(points, inicial),
            )
        )
        series.append((points, inicial))
        all_dates.update(data for data, _ in points)

    total_points: list[tuple[str, int]] = []
    for data in sorted(all_dates):
        soma = 0
        for points, inicial in series:
            valor = inicial
            for p_data, p_valor in points:
                if p_data > data:
                    break
                valor = p_valor
            soma += valor
        total_points.append((data, soma))

    # O delta do 1o ponto parte da soma dos iniciais: quem comeca o ano do
    # zero mostra o total criado, nao 0.
    total_inicial = sum(inicial for _, inicial in series)
    total = HistTotal(
        atual=sum(a.alocado for a in alocs),
        timeline=_to_hist_points(total_points, total_inicial),
    )

    return success_response(
        data=EsfAerHistorico(
            ano_ref=ano_ref,
            programas=programas,
            total=total,
        )
    )


def _esf_aer_key(
    tipo: str,
    modelo: str,
    grupo: str,
    prog: str,
    sub_prog: str | None,
    aplicacao: str | None,
) -> tuple[str, ...]:
    """Chave unica para identificar um EsforcoAereo."""
    return (
        tipo.strip(),
        modelo.strip(),
        grupo.strip(),
        prog.strip(),
        (sub_prog or '').strip(),
        (aplicacao or '').strip(),
    )


@router.put(
    '/',
    summary='Atualizar esforço aéreo em lote',
    status_code=HTTPStatus.OK,
    response_model=ApiResponse[EsfAerImportResponse],
    dependencies=[UpdateEsfAer],
)
async def update_esf_aer(
    session: Session,
    active_org: ActiveOrg,
    payload: EsfAerUpdateRequest,
):
    """Importa/atualiza Esforco Aereo em lote (escopado pela org ativa).

    O catalogo `EsforcoAereo` e compartilhado entre unidades; apenas as
    alocacoes (`EsfAerAloc`) sao por unidade. So as alocacoes da org ativa
    sao lidas, atualizadas, criadas ou zeradas.
    """
    ano_ref = payload.ano_ref

    # Trava a unidade ate o commit: uma importacao simultanea espera aqui e
    # so entao le, senao as duas partem do mesmo valor e o historico perde um
    # passo. A linha e a da unidade porque a alocacao nova ainda nao existe.
    await session.execute(
        select(Tenant.organizacao_id)
        .where(Tenant.organizacao_id == active_org)
        .with_for_update(key_share=True)
    )

    # 1. Buscar todos os EsforcoAereo existentes
    existing_result = await session.execute(select(EsforcoAereo))
    existing_rows = existing_result.scalars().all()

    # Mapa: chave -> EsforcoAereo
    db_map: dict[tuple[str, ...], EsforcoAereo] = {
        _esf_aer_key(
            r.tipo,
            r.modelo,
            r.grupo,
            r.prog,
            r.sub_prog,
            r.aplicacao,
        ): r
        for r in existing_rows
    }

    # 2. Buscar alocacoes existentes para o ano (apenas da org ativa)
    aloc_result = await session.execute(
        select(EsfAerAloc).where(
            EsfAerAloc.ano_ref == ano_ref,
            EsfAerAloc.uae == active_org,
        )
    )
    aloc_rows = aloc_result.scalars().all()

    # Mapa: esfaer_id -> EsfAerAloc
    aloc_map: dict[int, EsfAerAloc] = {a.esfaer_id: a for a in aloc_rows}

    # Mapa auxiliar: esfaer_id -> EsforcoAereo
    id_to_esf = {r.id: r for r in existing_rows}

    # Total antes (snapshot do DB, sem simulador)
    total_antes = sum(
        a.alocado
        for a in aloc_rows
        if 'SML'
        not in (
            id_to_esf[a.esfaer_id].descricao
            if a.esfaer_id in id_to_esf
            else ''
        )
    )

    # 3. Processar cada item do payload
    diff_rows: list[EsfAerDiffRow] = []
    historico_pendente: list[tuple[EsfAerAloc, int | None, int | None]] = []
    import_ids: set[int] = set()

    for item in payload.items:
        key = _esf_aer_key(
            item.tipo,
            item.modelo,
            item.grupo,
            item.programa,
            item.subprograma,
            item.aplicacao,
        )

        meses_kw = _meses_kwargs(item.meses_sagem)

        # 3a. EsforcoAereo novo?
        if key not in db_map:
            novo = EsforcoAereo(
                tipo=item.tipo.strip(),
                modelo=item.modelo.strip(),
                grupo=item.grupo.strip(),
                prog=item.programa.strip(),
                sub_prog=item.subprograma.strip() or None,
                aplicacao=item.aplicacao.strip() or None,
            )
            session.add(novo)
            await session.flush()
            db_map[key] = novo
            id_to_esf[novo.id] = novo

            nova_aloc = EsfAerAloc(
                esfaer_id=novo.id,
                ano_ref=ano_ref,
                uae=active_org,
                alocado=item.horas_alocadas,
                **meses_kw,
            )
            session.add(nova_aloc)
            aloc_map[novo.id] = nova_aloc
            import_ids.add(novo.id)
            historico_pendente.append((nova_aloc, None, item.horas_alocadas))
            diff_rows.append(
                EsfAerDiffRow(
                    descricao=novo.descricao,
                    antes=None,
                    depois=item.horas_alocadas,
                )
            )
            continue

        esf = db_map[key]
        import_ids.add(esf.id)
        antes = aloc_map[esf.id].alocado if esf.id in aloc_map else None

        # 3b. Alocacao existente para este ano?
        if esf.id in aloc_map:
            aloc = aloc_map[esf.id]
            aloc.alocado = item.horas_alocadas
            for i in range(12):
                setattr(aloc, f'm{i + 1}', item.meses_sagem[i])
        else:
            aloc = EsfAerAloc(
                esfaer_id=esf.id,
                ano_ref=ano_ref,
                uae=active_org,
                alocado=item.horas_alocadas,
                **meses_kw,
            )
            session.add(aloc)
            aloc_map[esf.id] = aloc

        historico_pendente.append((aloc, antes, item.horas_alocadas))
        diff_rows.append(
            EsfAerDiffRow(
                descricao=esf.descricao,
                antes=antes,
                depois=item.horas_alocadas,
            )
        )

    # 4. Detectar removidos (tinham alocacao no banco, nao vieram)
    removed_ids: list[int] = []

    for esfaer_id, aloc in aloc_map.items():
        if esfaer_id not in import_ids:
            historico_pendente.append((aloc, aloc.alocado, None))
            if aloc.alocado != 0:
                esf = id_to_esf.get(esfaer_id)
                descricao = esf.descricao if esf else f'ID {esfaer_id}'
                diff_rows.append(
                    EsfAerDiffRow(
                        descricao=descricao,
                        antes=aloc.alocado,
                        depois=None,
                    )
                )
            removed_ids.append(aloc.id)
            aloc.alocado = 0
            for i in range(1, 13):
                setattr(aloc, f'm{i}', 0)

    # 5. Registrar historico para alocacoes que mudaram
    await session.flush()
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    for aloc, antes, depois in historico_pendente:
        # None (criacao) e 0 sao o mesmo "nada alocado": normaliza antes de
        # comparar. Sem isso, criar/reimportar um programa em 0 grava um
        # registro espurio "0 -> 0" (None == 0 e False).
        if (antes or 0) == (depois or 0):
            continue
        session.add(
            EsfAerAlocHist(
                esf_aer_aloc_id=aloc.id,
                aloc_hist=antes or 0,
                timestamp=now,
            )
        )

    await session.commit()

    changed = [r for r in diff_rows if (r.antes or 0) != (r.depois or 0)]
    changed.sort(key=lambda r: r.descricao)

    # Total depois (todas as alocacoes vigentes, sem simulador)
    removed_set = set(removed_ids)
    total_depois = 0
    for eid, aloc in aloc_map.items():
        if aloc.id in removed_set:
            continue
        esf = id_to_esf.get(eid)
        if esf and 'SML' in esf.descricao:
            continue
        total_depois += aloc.alocado

    return success_response(
        data=EsfAerImportResponse(
            ano_ref=ano_ref,
            rows=changed,
            total_antes=total_antes,
            total_depois=total_depois,
        )
    )
