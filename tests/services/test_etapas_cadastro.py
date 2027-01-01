"""Validacao e gravacao de etapas (`services/etapas_cadastro.py`)."""

from datetime import date, time

import pytest
from sqlalchemy import event, select

from fcontrol_api.models.estatistica.esf_aer import EsforcoAereo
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
from fcontrol_api.models.shared.aeronaves import Aeronave
from fcontrol_api.schemas.estatistica.etapa import EtapaCreateNested
from fcontrol_api.services.etapas_cadastro import (
    coletar_erros,
    inserir_etapas,
)
from tests.factories import TripFactory, UserFactory

pytestmark = pytest.mark.anyio


@pytest.fixture
async def anvs(session):
    session.add_all([
        Aeronave(matricula='2850', active=True, sit='DI', obs=None),
        Aeronave(matricula='2851', active=True, sit='DI', obs=None),
        Aeronave(
            matricula='9990', active=True, sit='DI', obs=None, projeto='S8'
        ),
    ])
    await session.flush()


async def _mk_trip(session, uae='11gt'):
    user = UserFactory()
    session.add(user)
    await session.flush()
    trip = TripFactory(user_id=user.id, uae=uae)
    session.add(trip)
    await session.flush()
    return trip.id, trip.trig, user.nome_guerra


def _etapa(dep, arr, *, anv='2850', data=date(2025, 3, 10), trips=()):
    fim = arr.hour * 60 + arr.minute or 1440
    return EtapaCreateNested(
        data=data,
        origem='sbgl',
        destino='sbbr',
        dep=dep,
        arr=arr,
        tvoo=fim - (dep.hour * 60 + dep.minute),
        anv=anv,
        pousos=1,
        sagem=True,
        parte1=True,
        obs=None,
        tripulantes=[
            {'trip_id': t, 'func': 'mc', 'func_bordo': 'MC'} for t in trips
        ],
    )


async def _coletar(session, etapas):
    return await coletar_erros(
        session, etapas=etapas, is_simulador=False, active_org='11gt'
    )


async def test_problemas_em_etapas_diferentes_viram_duas_mensagens(
    session, anvs
):
    erros = await _coletar(
        session,
        [
            _etapa(time(8), time(9), anv='9990'),
            _etapa(time(10), time(11), anv='0000'),
        ],
    )

    assert erros == [
        'etapa[0]: Aeronave de simulador (9990) so pode ser usada '
        'em missao de simulador.',
        'etapa[1]: Aeronave 0000 nao encontrada',
    ]


async def test_voo_dividido_na_virada_do_dia_nao_tem_erro(session, anvs):
    trip, _, _ = await _mk_trip(session)

    erros = await _coletar(
        session,
        [
            _etapa(time(23, 55), time(0, 0), trips=[trip]),
            _etapa(
                time(0, 0), time(0, 25), data=date(2025, 3, 11), trips=[trip]
            ),
        ],
    )

    assert erros == []


async def test_coleta_todos_os_pares_do_payload(session, anvs):
    trip, _, _ = await _mk_trip(session)

    erros = await _coletar(
        session,
        [_etapa(time(8), time(9), trips=[trip]) for _ in range(3)],
    )

    pares = [(0, 1), (0, 2), (1, 2)]
    assert erros == [
        f'etapa[{a}] e etapa[{b}]: colisao de aeronave (2850) em 2025-03-10'
        for a, b in pares
    ] + [
        f'etapa[{a}] e etapa[{b}]: tripulante(s) em conflito de horario '
        f'em 2025-03-10 (trip_id: {trip})'
        for a, b in pares
    ]


async def test_tripulante_de_outra_org_nao_e_identificado(session, anvs):
    """A lista completa nao pode nomear militar alheio ja escalado."""
    alheio, trig, nome = await _mk_trip(session, uae='1gt')
    missao = Missao(titulo=None, obs=None, uae='1gt')
    session.add(missao)
    await session.flush()
    await inserir_etapas(
        session, missao.id, [_etapa(time(8), time(9), trips=[alheio])]
    )
    await session.flush()

    erros = await _coletar(
        session,
        [_etapa(time(8, 30), time(9, 30), anv='2851', trips=[alheio])],
    )

    # Outra aeronave: so a colisao de tripulante poderia nomear o militar.
    assert erros == [f'Tripulante(s) nao encontrado(s): {alheio}']
    assert not any(trig in erro or nome in erro for erro in erros)


async def test_etapa_mista_mostra_o_conflito_so_do_proprio(session, anvs):
    proprio, trig, nome = await _mk_trip(session)
    alheio, trig_alheio, nome_alheio = await _mk_trip(session, uae='1gt')
    ids = {}
    for uae, anv, trip in (('11gt', '2850', proprio), ('1gt', '9990', alheio)):
        missao = Missao(titulo=None, obs=None, uae=uae)
        session.add(missao)
        await session.flush()
        [ids[uae]] = await inserir_etapas(
            session,
            missao.id,
            [_etapa(time(8), time(9), anv=anv, trips=[trip])],
        )
    await session.flush()

    erros = await _coletar(
        session,
        [
            _etapa(
                time(8, 30),
                time(9, 30),
                anv='2851',
                trips=[proprio, alheio],
            )
        ],
    )

    assert erros == [
        f'Tripulante(s) nao encontrado(s): {alheio}',
        f'etapa[0]: Colisao de tripulantes em 2025-03-10: {trig} ({nome}) '
        f'ja escalado na etapa #{ids["11gt"]} (2850) 08:00-09:00.',
    ]
    assert not any(trig_alheio in e or nome_alheio in e for e in erros)


async def test_inserir_etapas_grava_todos_os_campos_e_filhos(session, anvs):
    trip, _, _ = await _mk_trip(session)
    session.add(Aeronave(matricula='AB12', active=True, sit='DI', obs=None))
    esf = EsforcoAereo(
        tipo='AVIAO',
        modelo='C-105',
        grupo='COMPREP',
        prog='PRPO',
        sub_prog=None,
        aplicacao=None,
    )
    tipo = TipoMissao(cod='ADT', desc='Adestramento')
    missao = Missao(titulo=None, obs=None, uae='11gt')
    session.add_all([esf, tipo, missao])
    await session.flush()

    completa = EtapaCreateNested(
        data=date(2025, 3, 10),
        origem='sbgl',
        destino='sbbr',
        dep=time(10),
        arr=time(11, 30),
        tvoo=90,
        anv='ab12',
        pousos=3,
        tow=15000,
        pax=21,
        carga=1200,
        comb=3400,
        lub=2.5,
        nivel='180',
        sagem=True,
        parte1=False,
        obs='Etapa completa',
        tripulantes=[{'trip_id': trip, 'func': 'lm', 'func_bordo': 'LM'}],
        oi_etapas=[
            {
                'esf_aer_id': esf.id,
                'tipo_missao_id': tipo.id,
                'reg': reg,
                'tvoo': tvoo,
            }
            for reg, tvoo in (('d', 55), ('n', 35))
        ],
        pqd=[{'tipo': 'LV', 'qtd': 12}],
        revo=[{'comb_transf': 800}],
        heavy_cds=[{'tipo': 'cds', 'peso': 500, 'dist': 40, 'radial': 270}],
    )
    ids = await inserir_etapas(
        session, missao.id, [completa, _etapa(time(8), time(9))]
    )
    await session.flush()
    missao_id, esf_id, tipo_id = missao.id, esf.id, tipo.id
    session.expire_all()

    primeira, segunda = [await session.get(Etapa, i) for i in ids]
    await session.refresh(primeira)
    await session.refresh(segunda)
    campos = (
        'missao_id data origem destino dep arr tvoo anv pousos tow pax '
        'carga comb lub nivel sagem parte1 obs'
    ).split()
    assert {c: getattr(primeira, c) for c in campos} == {
        'missao_id': missao_id,
        'data': date(2025, 3, 10),
        'origem': 'SBGL',
        'destino': 'SBBR',
        'dep': time(10),
        'arr': time(11, 30),
        'tvoo': 90,
        'anv': 'AB12',
        'pousos': 3,
        'tow': 15000,
        'pax': 21,
        'carga': 1200,
        'comb': 3400,
        'lub': 2.5,
        'nivel': '180',
        'sagem': True,
        'parte1': False,
        'obs': 'Etapa completa',
    }
    assert (segunda.dep, segunda.anv) == (time(8), '2850')

    async def filhos(model, *cols):
        rows = await session.execute(
            select(model.etapa_id, *(getattr(model, c) for c in cols))
            .where(model.etapa_id.in_(ids))
            .order_by(model.id)
        )
        return [tuple(row) for row in rows]

    assert await filhos(TripEtapa, 'trip_id', 'func', 'func_bordo') == [
        (ids[0], trip, 'lm', 'LM')
    ]
    assert await filhos(
        OIEtapa, 'esf_aer_id', 'tipo_missao_id', 'reg', 'tvoo'
    ) == [
        (ids[0], esf_id, tipo_id, 'd', 55),
        (ids[0], esf_id, tipo_id, 'n', 35),
    ]
    assert await filhos(PqdEtapa, 'tipo', 'qtd') == [(ids[0], 'LV', 12)]
    assert await filhos(REVOEtapa, 'comb_transf') == [(ids[0], 800)]
    assert await filhos(HeavyCDS, 'tipo', 'peso', 'dist', 'radial') == [
        (ids[0], 'cds', 500, 40, 270)
    ]


async def test_inserir_etapas_grava_na_ordem_sem_commit(session, anvs):
    trip, _, _ = await _mk_trip(session)
    missao = Missao(titulo=None, obs=None, uae='11gt')
    session.add(missao)
    await session.flush()
    commits = []
    event.listen(session.sync_session, 'after_commit', commits.append)

    ids = await inserir_etapas(
        session,
        missao.id,
        [
            _etapa(time(10), time(11), trips=[trip]),
            _etapa(time(8), time(9)),
        ],
    )
    await session.flush()

    assert commits == []
    gravadas = [await session.get(Etapa, i) for i in ids]
    assert [e.dep for e in gravadas] == [time(10), time(8)]
    assert {(e.origem, e.destino, e.missao_id) for e in gravadas} == {
        ('SBGL', 'SBBR', missao.id)
    }
    vinculos = await session.scalars(
        select(TripEtapa.etapa_id).where(TripEtapa.trip_id == trip)
    )
    assert vinculos.all() == [ids[0]]
