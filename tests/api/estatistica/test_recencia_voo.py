"""Último voo e DSV do Pau de Sebo.

O mais recente entre as etapas reais da PESSOA no projeto do tripulante,
por qualquer vínculo e em qualquer organização, nas posições a bordo da
função, e o `ultimo_voo` do cadastro de horas anteriores desse projeto.

Frota dos seeds: '2850' é C8 (kc-390) e '2860' é C1 (c-130).
"""

from datetime import date, time
from http import HTTPStatus

import pytest
from sqlalchemy import event, func, select

from fcontrol_api.models.estatistica.etapa import Etapa, Missao, TripEtapa
from fcontrol_api.models.estatistica.horas_anteriores import (
    HorasAntCadastro,
    HorasAntLinha,
)
from fcontrol_api.models.shared.aeronaves import Aeronave
from fcontrol_api.services.horas_voo import ultimo_voo_por_tripulante
from tests.factories import TripFactory, UserFactory

pytestmark = pytest.mark.anyio

KC390 = '2850'
C130 = '2860'
ANTIGO = date(2025, 3, 10)
RECENTE = date(2025, 5, 20)
CADASTRO = date(2025, 12, 1)


@pytest.fixture(autouse=True)
async def frota(session):
    session.add_all([
        Aeronave(matricula=KC390, active=True, sit='DI', obs=None),
        Aeronave(
            matricula=C130, active=True, sit='DI', obs=None, projeto='C1'
        ),
    ])
    await session.flush()


async def _tripulante(session, *, user_id=None, uae='11gt', proj='kc-390'):
    if user_id is None:
        user = UserFactory(unidade=uae)
        session.add(user)
        await session.flush()
        user_id = user.id
    trip = TripFactory(
        user_id=user_id,
        uae=uae,
        func='pil',
        oper='op',
        proj=proj,
    )
    session.add(trip)
    await session.flush()
    return trip


async def _voo(
    session,
    trip,
    data,
    *,
    anv=KC390,
    simulador=False,
    func_bordo='1P',
):
    """Missão da organização do vínculo, com uma etapa e ele a bordo."""
    missao = Missao(
        titulo=None, obs=None, uae=trip.uae, is_simulador=simulador
    )
    session.add(missao)
    await session.flush()
    etapa = Etapa(
        missao_id=missao.id,
        obs=None,
        data=data,
        origem='SBGL',
        destino='SBGL',
        dep=time(10, 0),
        arr=time(11, 0),
        anv=anv,
        pousos=1,
        tow=None,
        pax=None,
        carga=None,
        comb=None,
        lub=None,
        nivel=None,
        sagem=True,
        parte1=True,
    )
    session.add(etapa)
    await session.flush()
    session.add(
        TripEtapa(
            etapa_id=etapa.id,
            func='pil',
            func_bordo=func_bordo,
            trip_id=trip.id,
        )
    )
    await session.flush()


async def _cadastro(session, trip, ultimo_voo, *, projeto='C8', min_ano=0):
    session.add(HorasAntCadastro(user_id=trip.user_id, data_cadastro=CADASTRO))
    await session.flush()
    session.add(
        HorasAntLinha(
            user_id=trip.user_id,
            projeto=projeto,
            min_total=600,
            min_ano=min_ano,
            ultimo_voo=ultimo_voo,
        )
    )
    await session.flush()


async def _sebo(client, token, trip, **params):
    """Campos `voo` do tripulante no Pau de Sebo."""
    resp = await client.get(
        '/estatistica/sebo/',
        params={'func': 'pil', **params},
        headers={'Authorization': f'Bearer {token}'},
    )
    assert resp.status_code == HTTPStatus.OK
    data = resp.json()['data']
    return {i['trip_id']: i['voo'] for i in data}[trip.id]


async def _confere(session, client, token, trip, esperado):
    """Último voo e o DSV contado a partir dele, no ano corrente."""
    await session.commit()
    voo = await _sebo(client, token, trip)

    if esperado is None:
        assert (voo['data_ult_voo'], voo['dsv']) == (None, None)
        return

    # O DSV usa o dia UTC, o mesmo do relógio do banco no container.
    hoje = await session.scalar(select(func.current_date()))
    assert voo['data_ult_voo'] == esperado.isoformat()
    assert voo['dsv'] == (hoje - esperado).days


async def test_cadastro_mais_recente_que_a_etapa(client, session, token):
    trip = await _tripulante(session)
    await _voo(session, trip, ANTIGO)
    await _cadastro(session, trip, RECENTE)

    await _confere(session, client, token, trip, RECENTE)


async def test_etapa_mais_recente_que_o_cadastro(client, session, token):
    trip = await _tripulante(session)
    await _voo(session, trip, RECENTE)
    await _cadastro(session, trip, ANTIGO)

    await _confere(session, client, token, trip, RECENTE)


async def test_so_cadastro_gera_data_e_dsv(client, session, token):
    trip = await _tripulante(session)
    await _cadastro(session, trip, ANTIGO)

    await _confere(session, client, token, trip, ANTIGO)


async def test_outro_projeto_nao_conta(client, session, token):
    """Nem a etapa em c-130, nem a linha de c-130 do cadastro."""
    so_outro = await _tripulante(session)
    await _voo(session, so_outro, RECENTE, anv=C130)
    await _cadastro(session, so_outro, RECENTE, projeto='C1')

    await _confere(session, client, token, so_outro, None)

    await _voo(session, so_outro, ANTIGO)

    await _confere(session, client, token, so_outro, ANTIGO)


async def test_voo_por_outro_vinculo_e_organizacao_renova(
    client, session, token
):
    trip = await _tripulante(session)
    outro = await _tripulante(session, user_id=trip.user_id, uae='1gt')
    await _voo(session, trip, ANTIGO)
    await _voo(session, outro, RECENTE)

    await _confere(session, client, token, trip, RECENTE)


async def test_etapa_anterior_a_data_do_cadastro_conta(client, session, token):
    """Aqui não há a fronteira das horas: é o máximo, não a soma."""
    trip = await _tripulante(session)
    await _voo(session, trip, RECENTE)
    await _cadastro(session, trip, None)

    await _confere(session, client, token, trip, RECENTE)


async def test_simulador_nao_conta(client, session, token):
    """O que define simulador é a missão, sem depender de esforço aéreo."""
    trip = await _tripulante(session)
    await _voo(session, trip, ANTIGO)
    await _voo(session, trip, RECENTE, simulador=True)

    await _confere(session, client, token, trip, ANTIGO)


async def test_nunca_voou(client, session, token):
    trip = await _tripulante(session)

    await _confere(session, client, token, trip, None)


@pytest.mark.parametrize(
    ('func_bordo', 'renova'), [('O3', False), ('2P', True)]
)
async def test_so_as_posicoes_da_funcao(
    client, session, token, func_bordo, renova
):
    """O3 de piloto não renova, nem pelo outro vínculo; o cadastro, sem
    posição, entra."""
    trip = await _tripulante(session)
    outro = await _tripulante(session, user_id=trip.user_id, uae='1gt')
    await _cadastro(session, trip, ANTIGO)
    await _voo(session, outro, RECENTE, func_bordo=func_bordo)

    esperado = RECENTE if renova else ANTIGO
    await _confere(session, client, token, trip, esperado)


async def test_sebo_com_pos_ignora_o_cadastro(client, session, token):
    trip = await _tripulante(session)
    await _voo(session, trip, ANTIGO)
    await _cadastro(session, trip, RECENTE)
    await session.commit()

    voo = await _sebo(client, token, trip, pos='1P')

    assert voo['data_ult_voo'] == ANTIGO.isoformat()


async def test_sebo_ano_anterior_so_o_que_e_do_ano(client, session, token):
    """Só voo de dentro do ano consultado, e sem DSV; o do cadastro vale
    no ano dele, inclusive sobre uma etapa anterior à `data_cadastro`."""
    etapas = await _tripulante(session)
    await _voo(session, etapas, date(2024, 4, 1))
    await _voo(session, etapas, ANTIGO)
    await _voo(session, etapas, date(2026, 2, 1))
    cadastro = await _tripulante(session)
    await _voo(session, cadastro, ANTIGO)
    await _cadastro(session, cadastro, RECENTE, min_ano=60)
    await session.commit()

    for trip, ano, esperado in (
        (etapas, 2025, ANTIGO),
        (etapas, 2024, date(2024, 4, 1)),
        (cadastro, 2025, RECENTE),
    ):
        voo = await _sebo(client, token, trip, ano=ano)

        assert (voo['data_ult_voo'], voo['dsv']) == (
            esperado.isoformat(),
            None,
        )


async def test_servico_intervalo_recorta_etapas_e_cadastro(session):
    """Fora do intervalo, nem a etapa nem o `ultimo_voo` do cadastro."""
    trip = await _tripulante(session)
    await _voo(session, trip, date(2024, 4, 1))
    await _voo(session, trip, date(2026, 2, 1))
    await _cadastro(session, trip, RECENTE)

    async def em(ano):
        intervalo = (date(ano, 1, 1), date(ano, 12, 31))
        ultimos = await ultimo_voo_por_tripulante(
            session,
            [trip.id],
            posicoes=None,
            com_cadastro=True,
            intervalo=intervalo,
        )
        return ultimos[trip.id]

    assert await em(2024) == date(2024, 4, 1)
    assert await em(2025) == RECENTE
    assert await em(2023) is None


async def test_servico_uma_consulta_para_um_ou_tres(session):
    """Entrada para todo id pedido, sem consulta por tripulante."""
    voou = await _tripulante(session)
    so_cadastro = await _tripulante(session)
    nunca = await _tripulante(session)
    await _voo(session, voou, ANTIGO)
    await _cadastro(session, so_cadastro, RECENTE)
    consultas = []

    def contar(*_):
        consultas.append(1)

    async def ultimos(*trips):
        return await ultimo_voo_por_tripulante(
            session,
            [t.id for t in trips],
            posicoes=None,
            com_cadastro=True,
            intervalo=None,
        )

    motor = session.bind.engine.sync_engine
    event.listen(motor, 'before_cursor_execute', contar)
    try:
        um = await ultimos(voou)
        de_um = len(consultas)
        consultas.clear()
        tres = await ultimos(voou, so_cadastro, nunca)
        de_tres = len(consultas)
        consultas.clear()
        vazio = await ultimos()
        de_nenhum = len(consultas)
    finally:
        event.remove(motor, 'before_cursor_execute', contar)

    assert um == {voou.id: ANTIGO}
    assert tres == {voou.id: ANTIGO, so_cadastro.id: RECENTE, nunca.id: None}
    assert vazio == {}
    assert (de_um, de_tres, de_nenhum) == (1, 1, 0)
