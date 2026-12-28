"""Equalização de quadrinhos (/ops/quads/equalizacao).

Sai a mesma quantidade de cada tripulante do quadro, e quem tem menos fica
com 5. Só se sugere quando quem tem menos tem 10 ou mais.
"""

from datetime import date, timedelta
from http import HTTPStatus

import pytest
from sqlalchemy import func, select

from fcontrol_api.models.shared.notificacao import Notificacao
from fcontrol_api.models.shared.quads import Quad
from tests.factories import QuadFactory, TripFactory

pytestmark = pytest.mark.anyio

URL = '/ops/quads/equalizacao'
FILTRO = {'funcao': 'mc', 'tipo_quad': 1}
VAZIO = {'por_tripulante': 0, 'ids': [], 'itens': []}


def _auth(token):
    return {'Authorization': f'Bearer {token}'}


async def _mk_trip(session, user, *, lastros=0, datas=0, tipo=1, **kwargs):
    """Tripulante do quadro; as datas são dias seguidos desde 2020-01-01."""
    trip = TripFactory(**{
        'user_id': user.id,
        'uae': '11gt',
        'active': True,
        'func': 'mc',
        'oper': 'op',
        'data_op': date(2020, 1, 1),
        **kwargs,
    })
    session.add(trip)
    await session.flush()
    valores = [date(2020, 1, 1) + timedelta(d) for d in range(datas)]
    # Fora de ordem no banco: a ordem de saída é a do valor.
    session.add_all([
        QuadFactory(trip_id=trip.id, type_id=tipo, value=v)
        for v in [*reversed(valores), *[None] * lastros]
    ])
    await session.commit()
    return trip


async def _valores(session, trip_id, tipo=1):
    rows = await session.scalars(
        select(Quad.value)
        .where(Quad.trip_id == trip_id, Quad.type_id == tipo)
        .order_by(Quad.value.asc().nulls_first())
    )
    return list(rows)


async def _get(client, token, **filtro):
    resp = await client.get(
        URL, params={**FILTRO, **filtro}, headers=_auth(token)
    )
    assert resp.status_code == HTTPStatus.OK
    return resp.json()['data']


async def _delete(client, token, ids, **filtro):
    return await client.request(
        'DELETE',
        URL,
        json={**FILTRO, **filtro, 'ids': ids},
        headers=_auth(token),
    )


async def test_sai_igual_de_cada_um_lastro_antes_das_datas(
    client, session, users, token
):
    um, outro = users
    menor = await _mk_trip(session, um, lastros=2, datas=8)
    maior = await _mk_trip(
        session, outro, lastros=7, datas=6, data_op=date(2021, 1, 1)
    )

    sugestao = await _get(client, token)

    assert sugestao['por_tripulante'] == 5
    assert len(sugestao['ids']) == 10
    assert [
        (i['trip']['id'], i['total'], i['lastros'], i['datas'], i['ate'])
        for i in sugestao['itens']
    ] == [(menor.id, 10, 2, 3, '2020-01-03'), (maior.id, 13, 5, 0, None)]

    resp = await _delete(client, token, sugestao['ids'])

    assert resp.status_code == HTTPStatus.OK
    inicio = date(2020, 1, 1)
    assert await _valores(session, menor.id) == [
        inicio + timedelta(d) for d in range(3, 8)
    ]
    assert await _valores(session, maior.id) == [
        None,
        None,
        *[inicio + timedelta(d) for d in range(6)],
    ]
    # Decisão do produto: a equalização não avisa ninguém.
    assert await session.scalar(select(func.count(Notificacao.id))) == 0
    assert await _get(client, token) == VAZIO


async def test_abaixo_do_minimo_nao_sugere(client, session, users, token):
    um, outro = users
    await _mk_trip(session, um, datas=9)
    await _mk_trip(session, outro, datas=30)

    assert await _get(client, token) == VAZIO


async def test_tripulante_sem_quadrinho_impede(client, session, users, token):
    um, outro = users
    await _mk_trip(session, um, datas=12)
    await _mk_trip(session, outro)

    assert await _get(client, token) == VAZIO


async def test_quem_nao_esta_no_quadro_nao_conta(
    client, session, users, token
):
    """Aluno, sem data operacional, de outra função ou inativo: não entram
    na conta e nada sai deles. Outro quadrinho também fica como está."""
    um, outro = users
    dentro = await _mk_trip(session, um, datas=10)
    session.add_all([
        QuadFactory(trip_id=dentro.id, type_id=2) for _ in range(10)
    ])
    fora = [
        await _mk_trip(session, outro, datas=1, **{**extra})
        for extra in (
            {'oper': 'al'},
            {'data_op': None},
            {'func': 'lm'},
            {'active': False},
        )
    ]

    sugestao = await _get(client, token)
    assert [i['trip']['id'] for i in sugestao['itens']] == [dentro.id]

    resp = await _delete(client, token, sugestao['ids'])

    assert resp.status_code == HTTPStatus.OK
    assert len(await _valores(session, dentro.id)) == 5
    assert len(await _valores(session, dentro.id, tipo=2)) == 10
    for trip in fora:
        assert len(await _valores(session, trip.id)) == 1


async def test_recusa_se_os_quadrinhos_mudaram(client, session, users, token):
    um, _ = users
    trip = await _mk_trip(session, um, datas=10)
    ids = (await _get(client, token))['ids']
    session.add(QuadFactory(trip_id=trip.id, value=None))
    await session.commit()

    resp = await _delete(client, token, ids)

    assert resp.status_code == HTTPStatus.CONFLICT
    assert len(await _valores(session, trip.id)) == 11


async def test_repetir_nao_apaga_de_novo(client, session, users, token):
    um, _ = users
    trip = await _mk_trip(session, um, datas=20)
    ids = (await _get(client, token))['ids']

    assert (await _delete(client, token, ids)).status_code == HTTPStatus.OK
    resp = await _delete(client, token, ids)

    assert resp.status_code == HTTPStatus.CONFLICT
    assert len(await _valores(session, trip.id)) == 5


async def test_outra_org_nao_ve_nem_apaga(
    client, session, users, token, admin_1gt_token
):
    um, _ = users
    trip = await _mk_trip(session, um, datas=10)
    ids = (await _get(client, token))['ids']

    assert await _get(client, admin_1gt_token) == VAZIO
    resp = await _delete(client, admin_1gt_token, ids)

    assert resp.status_code == HTTPStatus.CONFLICT
    assert len(await _valores(session, trip.id)) == 10


async def test_exige_permissao_de_excluir(
    client, session, users, conceder, make_org_token
):
    """Lançar e editar quadrinho não basta."""
    um, outro = users
    trip = await _mk_trip(session, um, datas=10)
    await conceder(outro, 'ops.quadrinhos', 'view', 'create', 'update')
    tok = await make_org_token(outro, active_org='11gt')

    resp = await client.get(URL, params=FILTRO, headers=_auth(tok))
    assert resp.status_code == HTTPStatus.FORBIDDEN
    resp = await _delete(client, tok, [1])
    assert resp.status_code == HTTPStatus.FORBIDDEN
    assert len(await _valores(session, trip.id)) == 10

    # Com `delete`, o mesmo usuário passa.
    await conceder(outro, 'ops.quadrinhos', 'delete')
    resp = await client.get(URL, params=FILTRO, headers=_auth(tok))
    assert resp.status_code == HTTPStatus.OK
