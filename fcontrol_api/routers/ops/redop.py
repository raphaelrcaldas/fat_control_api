from datetime import date, datetime, time, timedelta
from http import HTTPStatus
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from fcontrol_api.database import get_session
from fcontrol_api.models.estatistica.etapa import (
    Etapa,
    HeavyCDS,
    PqdEtapa,
    REVOEtapa,
)
from fcontrol_api.models.shared.operacao import Operacao, OperacaoEtapa
from fcontrol_api.schemas.ops.redop import (
    HoraZulu,
    RedopOut,
    RedopTotais,
    RedopVoo,
)
from fcontrol_api.schemas.response import ApiErrorResponse, ApiResponse
from fcontrol_api.security import ActiveOrg, permission_checker
from fcontrol_api.services.redop import Voo, montar_voos
from fcontrol_api.utils.responses import success_response

Session = Annotated[AsyncSession, Depends(get_session)]

router = APIRouter(prefix='/operacoes', tags=['operacoes'])


def _voo_out(voo: Voo) -> RedopVoo:
    return RedopVoo(
        id=voo.etapas[0].id,
        anv=voo.etapas[0].anv,
        origem=voo.etapas[0].origem,
        destino=voo.etapas[-1].destino,
        inicio=voo.inicio,
        fim=voo.fim,
        etapas=len(voo.etapas),
        tvoo=voo.soma('tvoo'),
        comb=voo.soma('comb'),
        lub=voo.soma('lub'),
    )


@router.get(
    '/{op_id}/redop',
    summary='Obter REDOP da operação',
    status_code=HTTPStatus.OK,
    response_model=ApiResponse[RedopOut],
    dependencies=[Depends(permission_checker('ops.operacoes.redop', 'view'))],
    responses={
        HTTPStatus.NOT_FOUND: {
            'model': ApiErrorResponse,
            'description': 'Operação inexistente ou de outra organização.',
        },
    },
)
async def get_redop(
    op_id: int,
    session: Session,
    active_org: ActiveOrg,
    data: Annotated[
        date,
        Query(
            ge=date(2020, 1, 1),
            le=date(9998, 12, 31),
            description='Data de referência, em Zulu (UTC)',
        ),
    ],
    hora: Annotated[
        HoraZulu, Query(description='Hora de referência, em Zulu (UTC)')
    ] = time(0),
) -> ApiResponse[RedopOut]:
    """Relatório Diário Operacional: o voado na operação até a referência.

    Só operações da organização ativa; exige `ops.operacoes.redop.view`.
    Calculado a cada consulta: corrigir uma etapa antiga muda os relatórios
    passados.

    Conta só voo completo, de aeródromo a aeródromo. Etapas com `ROTA` na
    origem ou no destino são trechos de um voo e se emendam (mesma missão e
    aeronave, uma começando quando a outra termina). O voo inteiro entra
    pela hora do pouso; pousar na hora da referência conta. `dia` são as 24
    horas até a referência e `acumulado`, tudo desde o início.
    """
    existe = await session.scalar(
        select(Operacao.id).where(
            Operacao.id == op_id, Operacao.uae == active_org
        )
    )
    if not existe:
        raise HTTPException(
            status_code=HTTPStatus.NOT_FOUND,
            detail='Operação não encontrada',
        )

    referencia = datetime.combine(data, hora)
    inicio_dia = referencia - timedelta(days=1)

    na_op = (
        select(OperacaoEtapa.etapa_id)
        .where(OperacaoEtapa.operacao_id == op_id)
        .scalar_subquery()
    )
    etapas = await session.scalars(select(Etapa).where(Etapa.id.in_(na_op)))
    voos = montar_voos(etapas)

    # Filhas 1:N, cada uma somada na sua consulta: juntá-las multiplicaria.
    async def por_etapa(filha, *colunas, filtro=True):
        linhas = await session.execute(
            select(filha.etapa_id, *colunas)
            .where(filha.etapa_id.in_(na_op), filtro)
            .group_by(filha.etapa_id)
        )
        return {linha[0]: linha[1:] for linha in linhas}

    pqd = await por_etapa(PqdEtapa, func.sum(PqdEtapa.qtd))
    revo = await por_etapa(REVOEtapa, func.sum(REVOEtapa.comb_transf))
    lancadas = await por_etapa(
        HeavyCDS,
        func.count(),
        func.sum(HeavyCDS.peso),
        filtro=HeavyCDS.peso > 0,
    )

    def totais(lista: list[Voo]) -> RedopTotais:
        ids = [e.id for voo in lista for e in voo.etapas]

        def soma(campo):
            return sum(voo.soma(campo) or 0 for voo in lista)

        def soma_filha(valores, coluna=0):
            return sum(valores[i][coluna] for i in ids if i in valores)

        return RedopTotais(
            horas=soma('tvoo'),
            voos=len(lista),
            etapas=len(ids),
            pax=soma('pax'),
            carga=soma('carga'),
            comb=soma('comb'),
            lub=float(soma('lub')),
            pqd=soma_filha(pqd),
            cargas_lancadas=soma_filha(lancadas),
            peso_lancado=soma_filha(lancadas, 1),
            comb_transf=soma_filha(revo),
            sem_comb=sum(voo.soma('comb') is None for voo in lista),
        )

    completos = [v for v in voos if v.completo]
    acumulado = [v for v in completos if v.fim <= referencia]
    dia = [v for v in acumulado if v.fim > inicio_dia]

    return success_response(
        data=RedopOut(
            referencia=referencia,
            inicio_dia=inicio_dia,
            dia=totais(dia),
            acumulado=totais(acumulado),
            voos_dia=[_voo_out(v) for v in dia],
            em_andamento=[
                _voo_out(v) for v in completos if v.inicio < referencia < v.fim
            ],
            incompletos=[
                _voo_out(v)
                for v in voos
                if not v.completo and v.inicio < referencia
            ],
        )
    )
