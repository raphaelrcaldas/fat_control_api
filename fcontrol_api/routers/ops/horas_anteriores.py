"""Cadastro de horas de voo anteriores ao FATCONTROL, no contexto do
tripulante.

O cadastro é da **pessoa** (`user_id`): a rota recebe o tripulante, confere
que ele é da organização ativa e resolve o `user_id` por ele. Toda
organização onde a pessoa é tripulante ativa lê e sobrescreve o mesmo
cadastro; a auditoria guarda a organização de cada gravação. Especificação
em `docs/dominio/cadastro-horas-anteriores.md`.
"""

from http import HTTPStatus
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Path
from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from fcontrol_api.database import get_session
from fcontrol_api.models.estatistica.etapa import Etapa, Missao, TripEtapa
from fcontrol_api.models.estatistica.horas_anteriores import (
    HorasAntCadastro,
    HorasAntLinha,
)
from fcontrol_api.models.shared.aeronaves import Aeronave, ProjetoAnv
from fcontrol_api.models.shared.tripulantes import Tripulante
from fcontrol_api.models.shared.users import User
from fcontrol_api.schemas.estatistica.horas_anteriores import (
    HorasAntIn,
    HorasAntLinhaOut,
    HorasAntOut,
    ProjetoRef,
)
from fcontrol_api.schemas.response import ApiResponse
from fcontrol_api.security import (
    ActiveOrg,
    ensure_org_permission_or_owner,
    get_current_user,
    permission_checker,
)
from fcontrol_api.services.logs import log_user_action
from fcontrol_api.utils.responses import success_response

Session = Annotated[AsyncSession, Depends(get_session)]
CurrentUser = Annotated[User, Depends(get_current_user)]
TripId = Annotated[int, Path(ge=1, le=2_147_483_647)]
UpdateTrip = Depends(permission_checker('ops.tripulantes', 'update'))

router = APIRouter(prefix='/trips', tags=['trips'])

RESOURCE_LOG = 'estatistica.horas_anteriores'
NAO_ENCONTRADO = 'Tripulante não encontrado'
INATIVO = 'Tripulante inativo na organização'

# Catálogo inteiro (não só os projetos da org): a pessoa pode ter voado
# projeto que a organização ativa não opera, inclusive simulador.
CATALOGO = select(
    ProjetoAnv.id_projeto.label('projeto'),
    ProjetoAnv.modelo,
    ProjetoAnv.is_sim,
).order_by(ProjetoAnv.is_sim, ProjetoAnv.modelo)
LINHAS = (
    select(
        HorasAntLinha.projeto,
        HorasAntLinha.min_total,
        HorasAntLinha.min_ano,
        HorasAntLinha.ultimo_voo,
        ProjetoAnv.modelo,
        ProjetoAnv.is_sim,
    )
    .join(ProjetoAnv, ProjetoAnv.id_projeto == HorasAntLinha.projeto)
    .order_by(ProjetoAnv.is_sim, ProjetoAnv.modelo)
)


@router.get(
    '/{trip_id}/horas-anteriores',
    summary='Obter horas de voo anteriores de um tripulante',
)
async def get_horas_anteriores(
    trip_id: TripId,
    session: Session,
    active_org: ActiveOrg,
    current_user: CurrentUser,
) -> ApiResponse[HorasAntOut]:
    """Cadastro da pessoa do tripulante; dono-ou-permissão de leitura."""
    trip = await session.scalar(
        select(Tripulante).where(
            Tripulante.id == trip_id,
            Tripulante.uae == active_org,
        )
    )
    if trip is None:
        raise HTTPException(
            status_code=HTTPStatus.NOT_FOUND, detail=NAO_ENCONTRADO
        )
    await ensure_org_permission_or_owner(
        current_user,
        session,
        active_org,
        'ops.tripulantes',
        'view',
        trip.user_id,
    )

    cadastro = await session.get(HorasAntCadastro, trip.user_id)
    linhas = await session.execute(
        LINHAS.where(HorasAntLinha.user_id == trip.user_id)
    )
    catalogo = await session.execute(CATALOGO)
    return success_response(
        data=HorasAntOut(
            data_cadastro=cadastro.data_cadastro if cadastro else None,
            obs=cadastro.obs if cadastro else None,
            linhas=[HorasAntLinhaOut(**r._mapping) for r in linhas],
            avisos=[],
            catalogo=[ProjetoRef(**r._mapping) for r in catalogo],
        )
    )


@router.put(
    '/{trip_id}/horas-anteriores',
    summary='Substituir horas de voo anteriores de um tripulante',
)
async def put_horas_anteriores(
    trip_id: TripId,
    payload: HorasAntIn,
    session: Session,
    active_org: ActiveOrg,
    user: Annotated[User, UpdateTrip],
) -> ApiResponse[HorasAntOut]:
    """Substitui o cadastro inteiro da pessoa (data, obs e linhas)."""
    trip = await session.scalar(
        select(Tripulante).where(
            Tripulante.id == trip_id,
            Tripulante.uae == active_org,
        )
    )
    if trip is None:
        raise HTTPException(
            status_code=HTTPStatus.NOT_FOUND, detail=NAO_ENCONTRADO
        )
    if not trip.active:
        raise HTTPException(status_code=HTTPStatus.BAD_REQUEST, detail=INATIVO)

    catalogo = [
        ProjetoRef(**r._mapping) for r in await session.execute(CATALOGO)
    ]
    projetos = {li.projeto for li in payload.linhas}
    fora = sorted(projetos - {p.projeto for p in catalogo})
    if fora:
        raise HTTPException(
            status_code=HTTPStatus.UNPROCESSABLE_ENTITY,
            detail=f'Projeto fora do catálogo: {", ".join(fora)}',
        )

    user_id = trip.user_id
    # Trava o cabeçalho antes de ler o `before`: serializa as gravações do
    # mesmo cadastro (PUT × PUT, PUT × DELETE). `populate_existing` garante
    # os dados pós-trava mesmo com o objeto já no identity map.
    cadastro = await session.get(
        HorasAntCadastro,
        user_id,
        with_for_update=True,
        populate_existing=True,
    )
    before = None
    if cadastro is not None:
        anteriores = await session.scalars(
            select(HorasAntLinha)
            .where(HorasAntLinha.user_id == user_id)
            .order_by(HorasAntLinha.projeto)
        )
        before = {
            'uae': active_org,
            'trip_id': trip.id,
            'data_cadastro': cadastro.data_cadastro.isoformat(),
            'obs': cadastro.obs,
            'linhas': [
                {
                    'projeto': li.projeto,
                    'min_total': li.min_total,
                    'min_ano': li.min_ano,
                    'ultimo_voo': (
                        li.ultimo_voo.isoformat() if li.ultimo_voo else None
                    ),
                }
                for li in anteriores
            ],
        }

    linhas = sorted(payload.linhas, key=lambda li: li.projeto)
    try:
        await session.execute(
            delete(HorasAntLinha).where(HorasAntLinha.user_id == user_id)
        )
        if cadastro is None:
            session.add(
                HorasAntCadastro(
                    user_id=user_id,
                    data_cadastro=payload.data_cadastro,
                    obs=payload.obs,
                )
            )
        else:
            cadastro.data_cadastro = payload.data_cadastro
            cadastro.obs = payload.obs
        # Cabeçalho antes das linhas: sem `relationship`, a FK não ordena
        # o flush sozinha.
        await session.flush()
        session.add_all([
            HorasAntLinha(
                user_id=user_id,
                projeto=li.projeto,
                min_total=li.min_total,
                min_ano=li.min_ano,
                ultimo_voo=li.ultimo_voo,
            )
            for li in linhas
        ])
        await log_user_action(
            session=session,
            user_id=user.id,
            action='update',
            resource=RESOURCE_LOG,
            resource_id=user_id,
            before=before,
            after={
                'uae': active_org,
                'trip_id': trip.id,
                'data_cadastro': payload.data_cadastro.isoformat(),
                'obs': payload.obs,
                'linhas': [
                    {
                        'projeto': li.projeto,
                        'min_total': li.min_total,
                        'min_ano': li.min_ano,
                        'ultimo_voo': (
                            li.ultimo_voo.isoformat()
                            if li.ultimo_voo
                            else None
                        ),
                    }
                    for li in linhas
                ],
            },
        )
        await session.commit()
    except IntegrityError:
        # Dois casos, mesma resposta: dois PUTs simultâneos criando o
        # cabeçalho da mesma pessoa (sem cabeçalho não há o que travar; a
        # PK desempata) e projeto removido do catálogo entre a conferência
        # acima e o INSERT da linha (FK).
        await session.rollback()
        raise HTTPException(
            status_code=HTTPStatus.CONFLICT,
            detail='Cadastro alterado por outra gravação; recarregue',
        )

    # Projeto esquecido apaga as horas antigas dele: avisa quem salvou.
    # Só missões da org ativa, para não revelar dado de outra organização.
    esquecidos = await session.execute(
        select(
            ProjetoAnv.id_projeto.label('projeto'),
            ProjetoAnv.modelo,
            ProjetoAnv.is_sim,
        )
        .distinct()
        .select_from(Etapa)
        .join(Missao, Missao.id == Etapa.missao_id)
        .join(TripEtapa, TripEtapa.etapa_id == Etapa.id)
        .join(Tripulante, Tripulante.id == TripEtapa.trip_id)
        .join(Aeronave, Aeronave.matricula == Etapa.anv)
        .join(ProjetoAnv, ProjetoAnv.id_projeto == Aeronave.projeto)
        .where(
            Tripulante.user_id == user_id,
            Missao.uae == active_org,
            Etapa.data < payload.data_cadastro,
            ProjetoAnv.id_projeto.not_in(sorted(projetos)),
        )
        .order_by(ProjetoAnv.is_sim, ProjetoAnv.modelo)
    )
    modelos = {p.projeto: p for p in catalogo}
    # Mesma ordem do GET: a do catálogo, que vem ordenado pelo banco
    # (collation), não a de codepoint do Python.
    ordem = {p.projeto: i for i, p in enumerate(catalogo)}
    return success_response(
        data=HorasAntOut(
            data_cadastro=payload.data_cadastro,
            obs=payload.obs,
            linhas=sorted(
                (
                    HorasAntLinhaOut(
                        projeto=li.projeto,
                        min_total=li.min_total,
                        min_ano=li.min_ano,
                        ultimo_voo=li.ultimo_voo,
                        modelo=modelos[li.projeto].modelo,
                        is_sim=modelos[li.projeto].is_sim,
                    )
                    for li in linhas
                ),
                key=lambda li: ordem[li.projeto],
            ),
            avisos=[ProjetoRef(**r._mapping) for r in esquecidos],
            catalogo=catalogo,
        ),
        message='Horas anteriores salvas',
    )


@router.delete(
    '/{trip_id}/horas-anteriores',
    summary='Excluir horas de voo anteriores de um tripulante',
)
async def delete_horas_anteriores(
    trip_id: TripId,
    session: Session,
    active_org: ActiveOrg,
    user: Annotated[User, UpdateTrip],
) -> ApiResponse[None]:
    """Apaga o cadastro inteiro da pessoa (as linhas vão em cascata)."""
    trip = await session.scalar(
        select(Tripulante).where(
            Tripulante.id == trip_id,
            Tripulante.uae == active_org,
        )
    )
    if trip is None:
        raise HTTPException(
            status_code=HTTPStatus.NOT_FOUND, detail=NAO_ENCONTRADO
        )
    if not trip.active:
        raise HTTPException(status_code=HTTPStatus.BAD_REQUEST, detail=INATIVO)

    # Mesma trava do PUT: o `before` auditado é o estado pós-trava.
    cadastro = await session.get(
        HorasAntCadastro,
        trip.user_id,
        with_for_update=True,
        populate_existing=True,
    )
    if cadastro is None:
        raise HTTPException(
            status_code=HTTPStatus.NOT_FOUND,
            detail='Cadastro de horas não encontrado',
        )
    anteriores = await session.scalars(
        select(HorasAntLinha)
        .where(HorasAntLinha.user_id == trip.user_id)
        .order_by(HorasAntLinha.projeto)
    )
    await log_user_action(
        session=session,
        user_id=user.id,
        action='delete',
        resource=RESOURCE_LOG,
        resource_id=trip.user_id,
        before={
            'uae': active_org,
            'trip_id': trip.id,
            'data_cadastro': cadastro.data_cadastro.isoformat(),
            'obs': cadastro.obs,
            'linhas': [
                {
                    'projeto': li.projeto,
                    'min_total': li.min_total,
                    'min_ano': li.min_ano,
                    'ultimo_voo': (
                        li.ultimo_voo.isoformat() if li.ultimo_voo else None
                    ),
                }
                for li in anteriores
            ],
        },
    )
    await session.execute(
        delete(HorasAntCadastro).where(
            HorasAntCadastro.user_id == trip.user_id
        )
    )
    await session.commit()
    return success_response(message='Horas anteriores excluídas')
