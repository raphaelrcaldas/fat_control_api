from datetime import datetime, timezone
from http import HTTPStatus
from typing import Annotated

from fastapi import APIRouter, Depends, Query
from sqlalchemy import extract, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from fcontrol_api.database import get_session
from fcontrol_api.models.estatistica.etapa import (
    Etapa,
    Missao,
    OIEtapa,
)
from fcontrol_api.models.shared.aeronaves import (
    Aeronave,
    ProjetoAnv,
    TenantProjeto,
)
from fcontrol_api.schemas.estatistica.horas_anv import (
    AnvHorasResponse,
    AnvHorasRow,
    AnvMesData,
)
from fcontrol_api.schemas.response import ApiResponse
from fcontrol_api.security import ActiveOrg, permission_checker
from fcontrol_api.utils.responses import success_response

Session = Annotated[AsyncSession, Depends(get_session)]
AnoRef = Annotated[
    int,
    Query(ge=2020, le=9999, description='Ano da data da etapa (UTC)'),
]

router = APIRouter(prefix='/horas-anv', tags=['estatistica'])


@router.get(
    '/',
    summary='Obter horas e pousos por aeronave e mês no ano',
    status_code=HTTPStatus.OK,
    response_model=ApiResponse[AnvHorasResponse],
    # Mesmo recurso que o menu do client usa para a tela.
    dependencies=[Depends(permission_checker('ops.aeronaves', 'view'))],
)
async def get_horas_anv(
    session: Session,
    active_org: ActiveOrg,
    ano_ref: AnoRef,
):
    """Horas e pousos por aeronave, por mes, no ano de referencia.

    No ano corrente (Zulu) entra a frota ativa, com ou sem voo, e a
    inativa que voou no ano; num ano anterior, so a que voou nele. Ano
    futuro segue a regra do corrente. Frota e horas sao as da
    organizacao ativa, sem simulador. Exige `ops.aeronaves.view`.

    **Etapa sem OI nao soma.** O quadro mede a producao imputada ao
    esforco aereo da unidade — nao o horimetro da celula. Voo lancado
    sem OI fica fora ate alguem imputa-lo.

    Mesma regra de OI que `/indicadores`, mas **nao ha paridade plena**
    com ele: aqui o recorte de simulador e por `ProjetoAnv.is_sim` (a
    aeronave e de projeto de simulador), la e por `Missao.is_simulador`
    (o voo foi lancado como simulador). Aeronave real em missao de
    simulador soma aqui e nao soma la.
    """
    # Escopo por org: só a frota dos projetos operados pela org ativa.
    projetos_org = select(TenantProjeto.projeto).where(
        TenantProjeto.uae == active_org
    )

    # "Tem esforco aereo imputado" — a regra que define o que soma.
    com_oi = select(OIEtapa.id).where(OIEtapa.etapa_id == Etapa.id).exists()

    # ANVs que produziram no ano, nas missoes DESTA org: sempre tem linha,
    # mesmo inativas (senao o ano perderia a producao delas).
    anvs_com_voo = (
        select(Etapa.anv)
        .join(Missao, Missao.id == Etapa.missao_id)
        .where(
            Missao.uae == active_org,
            extract('year', Etapa.data) == ano_ref,
            com_oi,
        )
        .distinct()
        .scalar_subquery()
    )

    # A ativa sem voo so entra no ano corrente: `active` e estado atual e
    # nao diz se ela estava na frota num ano anterior.
    voou = Aeronave.matricula.in_(anvs_com_voo)
    passado = ano_ref < datetime.now(timezone.utc).year

    valid_filter = [
        Aeronave.projeto.in_(projetos_org),
        ProjetoAnv.is_sim.is_(False),
        voou if passado else or_(Aeronave.active.is_(True), voou),
    ]

    anvs_result = await session.execute(
        select(Aeronave.matricula)
        .join(ProjetoAnv, ProjetoAnv.id_projeto == Aeronave.projeto)
        .where(*valid_filter)
        .order_by(Aeronave.matricula)
    )
    valid_anvs = [r[0] for r in anvs_result.all()]

    if not valid_anvs:
        return success_response(
            data=AnvHorasResponse(
                items=[],
                total_meses=[AnvMesData(tvoo=0, pousos=0) for _ in range(12)],
                total_tvoo=0,
                total_pousos=0,
            )
        )

    # Agregar etapas por ANV e mes
    mes_col = extract('month', Etapa.data).label('mes')

    agg = await session.execute(
        select(
            Etapa.anv,
            mes_col,
            func.coalesce(func.sum(Etapa.tvoo), 0).label('tvoo'),
            func.coalesce(func.sum(Etapa.pousos), 0).label('pousos'),
        )
        .join(Missao, Missao.id == Etapa.missao_id)
        .where(
            Missao.uae == active_org,
            extract('year', Etapa.data) == ano_ref,
            Etapa.anv.in_(valid_anvs),
            # EXISTS, nao JOIN: somar `Etapa.tvoo` sobre um JOIN com as
            # N OIs multiplicaria as horas da etapa por elas.
            com_oi,
        )
        .group_by(Etapa.anv, mes_col)
    )

    lookup: dict[tuple[str, int], tuple[int, int]] = {
        (r.anv, int(r.mes)): (r.tvoo, r.pousos) for r in agg.all()
    }

    # Montar resposta
    items: list[AnvHorasRow] = []
    t_tvoo = [0] * 12
    t_pousos = [0] * 12
    g_tvoo = 0
    g_pousos = 0

    for anv in valid_anvs:
        meses = []
        r_tvoo = 0
        r_pousos = 0
        for m in range(1, 13):
            tv, po = lookup.get((anv, m), (0, 0))
            meses.append(AnvMesData(tvoo=tv, pousos=po))
            r_tvoo += tv
            r_pousos += po
            t_tvoo[m - 1] += tv
            t_pousos[m - 1] += po

        items.append(
            AnvHorasRow(
                matricula=anv,
                meses=meses,
                total_tvoo=r_tvoo,
                total_pousos=r_pousos,
            )
        )
        g_tvoo += r_tvoo
        g_pousos += r_pousos

    total_meses = [
        AnvMesData(
            tvoo=t_tvoo[i],
            pousos=t_pousos[i],
        )
        for i in range(12)
    ]

    return success_response(
        data=AnvHorasResponse(
            items=items,
            total_meses=total_meses,
            total_tvoo=g_tvoo,
            total_pousos=g_pousos,
        )
    )
