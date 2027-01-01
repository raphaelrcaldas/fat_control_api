"""Validacao e gravacao de etapas novas de uma missao."""

from itertools import combinations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from fcontrol_api.models.estatistica.etapa import Etapa
from fcontrol_api.models.shared.tripulantes import Tripulante
from fcontrol_api.schemas.estatistica.etapa import EtapaCreateNested
from fcontrol_api.services.etapas import (
    add_filhos_etapa,
    assert_anv_simulador_consistency,
    assert_no_anv_collision,
    assert_no_internal_anv_collision,
    assert_no_internal_trip_collision,
    assert_no_trip_collision,
    assert_tripulantes_da_org,
)


async def coletar_erros(
    session: AsyncSession,
    *,
    etapas: list[EtapaCreateNested],
    is_simulador: bool,
    active_org: str,
) -> list[str]:
    """Mensagens de tudo que impede gravar as etapas; vazia se nada impede.

    A ordem e contrato: a rota HTTP devolve so a primeira. Dentro de uma
    etapa, a primeira falha encerra as checagens dela.
    """
    erros: list[str] = []
    rotuladas = [(f'etapa[{i}]', e) for i, e in enumerate(etapas)]

    # Entre etapas do proprio payload, par a par: as asserts param no
    # primeiro conflito.
    if not is_simulador:
        for par in combinations(rotuladas, 2):
            try:
                assert_no_internal_anv_collision([
                    (label, e.data, e.anv, e.dep, e.arr) for label, e in par
                ])
            except ValueError as exc:
                erros.append(str(exc))

    for par in combinations(rotuladas, 2):
        try:
            assert_no_internal_trip_collision([
                (
                    label,
                    e.data,
                    [t.trip_id for t in e.tripulantes],
                    e.dep,
                    e.arr,
                )
                for label, e in par
            ])
        except ValueError as exc:
            erros.append(str(exc))

    # Escopo do ALVO: o gate autoriza a acao, nao o tripulante cujo id
    # veio no corpo. Em lote: uma query para todas as etapas.
    pedidos = [t.trip_id for e in etapas for t in e.tripulantes]
    # So preenchido quando ha alheio no lote.
    da_org: set[int] | None = None
    try:
        await assert_tripulantes_da_org(
            session, trip_ids=pedidos, uae=active_org
        )
    except ValueError as exc:
        erros.append(str(exc))
        da_org = set(
            await session.scalars(
                select(Tripulante.id).where(
                    Tripulante.id.in_(pedidos), Tripulante.uae == active_org
                )
            )
        )

    for label, etapa in rotuladas:
        # A mensagem de colisao traz trigrama e nome de guerra: tripulante
        # de outra org nao entra na consulta.
        trip_ids = [
            t.trip_id
            for t in etapa.tripulantes
            if da_org is None or t.trip_id in da_org
        ]
        try:
            await assert_anv_simulador_consistency(
                session,
                pairs=[(etapa.anv, is_simulador)],
            )
            if not is_simulador:
                await assert_no_anv_collision(
                    session,
                    data=etapa.data,
                    anv=etapa.anv,
                    dep=etapa.dep,
                    arr=etapa.arr,
                    active_org=active_org,
                )
            await assert_no_trip_collision(
                session,
                data=etapa.data,
                dep=etapa.dep,
                arr=etapa.arr,
                trip_ids=trip_ids,
                active_org=active_org,
            )
        except ValueError as exc:
            erros.append(f'{label}: {exc}')

    return erros


async def inserir_etapas(
    session: AsyncSession,
    missao_id: int,
    etapas: list[EtapaCreateNested],
) -> list[int]:
    """Grava as etapas e seus filhos; ids na ordem recebida. Sem commit.

    Nao valida: chame `coletar_erros` antes. `tvoo` nao vai no insert,
    o banco o calcula.
    """
    ids: list[int] = []
    for etapa_in in etapas:
        etapa = Etapa(
            missao_id=missao_id,
            data=etapa_in.data,
            origem=etapa_in.origem.upper(),
            destino=etapa_in.destino.upper(),
            dep=etapa_in.dep,
            arr=etapa_in.arr,
            anv=etapa_in.anv.upper(),
            pousos=etapa_in.pousos,
            tow=etapa_in.tow,
            pax=etapa_in.pax,
            carga=etapa_in.carga,
            comb=etapa_in.comb,
            lub=etapa_in.lub,
            nivel=etapa_in.nivel,
            sagem=etapa_in.sagem,
            parte1=etapa_in.parte1,
            obs=etapa_in.obs,
        )
        session.add(etapa)
        await session.flush()
        ids.append(etapa.id)

        add_filhos_etapa(
            session,
            etapa.id,
            tripulantes=etapa_in.tripulantes,
            oi_etapas=etapa_in.oi_etapas,
            pqd=etapa_in.pqd,
            revo=etapa_in.revo,
            heavy_cds=etapa_in.heavy_cds,
        )
    return ids
