from datetime import UTC, datetime
from http import HTTPStatus
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Path, Query
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from fcontrol_api.database import get_session
from fcontrol_api.models.estatistica.etapa import Etapa, TripEtapa
from fcontrol_api.models.shared.tripulantes import Tripulante
from fcontrol_api.models.shared.users import User
from fcontrol_api.schemas.estatistica.relatorio_anual import (
    RelatorioAnual,
    TripulanteRelatorio,
)
from fcontrol_api.schemas.response import ApiResponse
from fcontrol_api.security import (
    ActiveOrg,
    ensure_org_permission_or_owner,
    get_current_user,
)
from fcontrol_api.services.horas_voo import etapas_da_pessoa, janela_do_ano
from fcontrol_api.services.relatorio_anual import (
    EtapaApurada,
    apurar_por_projeto,
    apurar_resumo,
    somar_saldo,
)
from fcontrol_api.utils.responses import success_response

Session = Annotated[AsyncSession, Depends(get_session)]
CurrentUser = Annotated[User, Depends(get_current_user)]

router = APIRouter(prefix='/tripulantes', tags=['estatistica'])


@router.get(
    '/{trip_id}/relatorio-anual',
    summary='Obter relatório anual de horas de um tripulante',
)
async def get_relatorio_anual(
    trip_id: Annotated[int, Path(ge=1, le=2_147_483_647)],
    session: Session,
    active_org: ActiveOrg,
    current_user: CurrentUser,
    ano: Annotated[int | None, Query(ge=2020, le=9999)] = None,
) -> ApiResponse[RelatorioAnual]:
    """Relatorio individual com acesso dono-ou-permissao na org ativa.

    Quem pode ver segue a org ativa; as horas sao da pessoa, em todas as
    organizacoes, so como agregados. A fronteira do ano vem do cadastro de
    horas anteriores (`janela_do_ano`). Etapas com data posterior a hoje
    (dia UTC, como a data da etapa) ficam fora de tudo.
    """
    trip = await session.scalar(
        select(Tripulante).where(
            Tripulante.id == trip_id,
            Tripulante.uae == active_org,
        )
    )
    if trip is None:
        raise HTTPException(
            status_code=HTTPStatus.NOT_FOUND,
            detail='Tripulante não encontrado',
        )
    await ensure_org_permission_or_owner(
        current_user,
        session,
        active_org,
        'ops.tripulantes',
        'view',
        trip.user_id,
    )

    hoje = datetime.now(UTC).date()
    ref_ano = ano if ano is not None else hoje.year
    # Voo que ainda nao ocorreu nao compoe horas nem "ultimo voo".
    janela = await janela_do_ano(session, trip.user_id, ref_ano, hoje)
    rows = (
        await session.execute(
            etapas_da_pessoa(
                trip.user_id, janela.inicio, janela.fim, funcoes_de=active_org
            ).order_by(Etapa.data, Etapa.id, TripEtapa.func)
        )
    ).all()
    etapas = [
        EtapaApurada(**{
            campo: r._mapping[campo]
            for campo in EtapaApurada.__dataclass_fields__
        })
        for r in rows
    ]
    aeronaves = apurar_resumo([e for e in etapas if not e.is_simulador])
    simuladores = apurar_resumo([e for e in etapas if e.is_simulador])
    for saldo in janela.saldos:
        somar_saldo((simuladores if saldo.is_sim else aeronaves).total, saldo)
    return success_response(
        data=RelatorioAnual(
            ano=ref_ano,
            tripulante=TripulanteRelatorio(
                id=trip.id,
                user_id=trip.user_id,
                trig=trip.trig,
                p_g=trip.user.posto.short,
                nome_guerra=trip.user.nome_guerra,
                nome_completo=trip.user.nome_completo,
            ),
            aeronaves=aeronaves,
            simuladores=simuladores,
            por_projeto=(
                apurar_por_projeto(rows, janela.saldos)
                if janela.disponivel
                else None
            ),
            por_projeto_motivo=(
                None
                if janela.disponivel
                else 'Ano anterior à data de cadastro das horas'
            ),
            data_cadastro=janela.data_cadastro,
        )
    )
