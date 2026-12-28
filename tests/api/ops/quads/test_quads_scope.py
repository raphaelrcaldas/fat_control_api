"""Isolamento cross-org de quadrinhos (/quads).

Quads penduram num tripulante (escopo `Tripulante.uae`). A limpeza de
órfãos só remove quads de tripulantes inativos DA org ativa.
"""

from datetime import date
from http import HTTPStatus

import pytest
from sqlalchemy import select

from fcontrol_api.models.shared.notificacao import Notificacao
from fcontrol_api.models.shared.quads import Quad, QuadsGroup, QuadsType
from tests.factories import QuadFactory, TripFactory, UserFactory

pytestmark = pytest.mark.anyio

ORFAOS_URL = '/ops/quads/orfaos'


def _auth(token):
    return {'Authorization': f'Bearer {token}'}


async def _mk_trip(session, *, uae, active, func='mc', **user_kwargs):
    user = UserFactory(unidade=uae, **user_kwargs)
    user.active = active
    session.add(user)
    await session.flush()
    trip = TripFactory(user_id=user.id, uae=uae, active=active, func=func)
    session.add(trip)
    await session.flush()
    return trip


async def test_orfaos_ordenados_por_antiguidade(client, session, token):
    """Posto mais antigo primeiro; no mesmo posto, ult_promo mais antiga.

    O endpoint agrupa por tripulante: o join de User/PostoGrad só para
    ordenar não pode duplicar linha nem alterar `quads_count`.
    """
    trips = {
        'cb_novo': await _mk_trip(
            session,
            uae='11gt',
            active=False,
            p_g='cb',
            ult_promo=date(2020, 1, 1),
        ),
        'um_t': await _mk_trip(
            session,
            uae='11gt',
            active=False,
            p_g='1t',
            ult_promo=date(2022, 1, 1),
        ),
        'cb_antigo': await _mk_trip(
            session,
            uae='11gt',
            active=False,
            p_g='cb',
            ult_promo=date(2015, 1, 1),
        ),
    }
    for trip in trips.values():
        session.add(QuadFactory(trip_id=trip.id))
        session.add(QuadFactory(trip_id=trip.id))
    await session.commit()

    resp = await client.get(
        ORFAOS_URL,
        params={'funcao': 'mc', 'tipo_quad': 1},
        headers=_auth(token),
    )
    assert resp.status_code == HTTPStatus.OK
    esperado = [
        trips['um_t'].id,
        trips['cb_antigo'].id,
        trips['cb_novo'].id,
    ]
    entradas = resp.json()['data']
    assert [
        e['trip']['id'] for e in entradas if e['trip']['id'] in esperado
    ] == (esperado)
    assert all(e['quads_count'] == 2 for e in entradas)


async def test_orfaos_delete_nao_remove_de_outra_org(client, session, token):
    """Admin da '11gt' não apaga quad órfão de tripulante inativo da '1gt'."""
    trip1 = await _mk_trip(session, uae='1gt', active=False)
    quad = QuadFactory(trip_id=trip1.id)
    session.add(quad)
    await session.commit()

    resp = await client.request(
        'DELETE',
        ORFAOS_URL,
        json={'trip_ids': [trip1.id], 'tipo_quad': 1},
        headers=_auth(token),
    )
    assert resp.status_code == HTTPStatus.OK

    # O quad da '1gt' continua no banco.
    still = await session.get(Quad, quad.id)
    assert still is not None


async def test_orfaos_delete_da_propria_org_remove(
    client, session, admin_1gt_token
):
    """Controle positivo: admin da '1gt' remove o próprio quad órfão."""
    trip1 = await _mk_trip(session, uae='1gt', active=False)
    quad = QuadFactory(trip_id=trip1.id)
    session.add(quad)
    await session.commit()

    resp = await client.request(
        'DELETE',
        ORFAOS_URL,
        json={'trip_ids': [trip1.id], 'tipo_quad': 1},
        headers=_auth(admin_1gt_token),
    )
    assert resp.status_code == HTTPStatus.OK

    session.expire_all()
    gone = await session.get(Quad, quad.id)
    assert gone is None


async def test_orfaos_exige_permissao_de_excluir(
    client, session, users, conceder, make_org_token
):
    """Lançar e editar quadrinho não basta para a limpeza."""
    trip = await _mk_trip(session, uae='11gt', active=False)
    quad = QuadFactory(trip_id=trip.id)
    session.add(quad)
    await session.commit()
    _, outro = users
    await conceder(outro, 'ops.quadrinhos', 'view', 'create', 'update')
    tok = await make_org_token(outro, active_org='11gt')

    async def pedir():
        lista = await client.get(
            ORFAOS_URL,
            params={'funcao': 'mc', 'tipo_quad': 1},
            headers=_auth(tok),
        )
        limpeza = await client.request(
            'DELETE',
            ORFAOS_URL,
            json={'trip_ids': [trip.id], 'tipo_quad': 1},
            headers=_auth(tok),
        )
        return lista.status_code, limpeza.status_code

    assert await pedir() == (HTTPStatus.FORBIDDEN, HTTPStatus.FORBIDDEN)
    await conceder(outro, 'ops.quadrinhos', 'delete')
    assert await pedir() == (HTTPStatus.OK, HTTPStatus.OK)


async def test_orfaos_so_da_funcao_e_do_quadrinho(client, session, token):
    """Lista e limpeza valem só para a função e o quadrinho pedidos."""
    mc = await _mk_trip(session, uae='11gt', active=False)
    lm = await _mk_trip(session, uae='11gt', active=False, func='lm')
    do_tipo = QuadFactory(trip_id=mc.id)
    outro_tipo = QuadFactory(trip_id=mc.id, type_id=2)
    outra_funcao = QuadFactory(trip_id=lm.id)
    session.add_all([do_tipo, outro_tipo, outra_funcao])
    await session.commit()
    ids = [q.id for q in (do_tipo, outro_tipo, outra_funcao)]

    resp = await client.get(
        ORFAOS_URL,
        params={'funcao': 'mc', 'tipo_quad': 1},
        headers=_auth(token),
    )
    assert [
        (e['trip']['id'], e['quads_count']) for e in resp.json()['data']
    ] == [(mc.id, 1)]

    resp = await client.request(
        'DELETE',
        ORFAOS_URL,
        json={'trip_ids': [mc.id], 'tipo_quad': 1},
        headers=_auth(token),
    )
    assert resp.json()['data'] == {'deleted': 1, 'trips': 1}
    restam = await session.scalars(select(Quad.id).where(Quad.id.in_(ids)))
    assert sorted(restam) == sorted(ids[1:])


async def test_create_recusa_tipo_de_outra_org(client, session, trip, token):
    """`type_id` também é multi-tenant: `quads_type` pende de `quads_group`.

    Sem esta amarra o gestor da '11gt' gravava quadrinho com tipo da
    '1gt' — e, desde as notificações, o RÓTULO desse tipo passava a ser
    persistido no payload entregue ao tripulante.
    """
    grupo_1gt = QuadsGroup(short='alheio', long='grupo da 1gt', uae='1gt')
    session.add(grupo_1gt)
    await session.flush()
    tipo_1gt = QuadsType(group_id=grupo_1gt.id, short='alh', long='alheio')
    session.add(tipo_1gt)
    await session.commit()
    await session.refresh(tipo_1gt)

    response = await client.post(
        '/ops/quads/',
        json=[
            {
                'value': date.today().isoformat(),
                'type_id': tipo_1gt.id,
                'description': 'tipo de outra org',
                'trip_id': trip.id,
            }
        ],
        headers=_auth(token),
    )

    assert response.status_code == HTTPStatus.NOT_FOUND
    assert response.json()['message'] == 'Tipo de quadrinho não encontrado'

    gravado = await session.scalar(
        select(Quad).where(Quad.type_id == tipo_1gt.id)
    )
    assert gravado is None

    notificado = await session.scalar(
        select(Notificacao).where(Notificacao.recurso == 'ops.quadro')
    )
    assert notificado is None
