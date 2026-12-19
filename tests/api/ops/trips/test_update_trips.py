"""
Testes para o endpoint PUT /ops/trips/{id}.

Este endpoint atualiza um tripulante existente.
"""

import json
from datetime import date
from http import HTTPStatus

import pytest
from sqlalchemy import select

from fcontrol_api.models.security.logs import UserActionLog
from fcontrol_api.models.shared.tripulantes import Tripulante
from tests.factories import TripFactory

pytestmark = pytest.mark.anyio


async def test_update_trip_success(client, trip, token):
    """Testa atualização de tripulante com sucesso."""
    update_data = {
        'trig': 'new',
        'active': True,
        'func': 'pil',
        'oper': 'op',
        'proj': 'kc-390',
        'data_op': '2020-01-15',
    }

    response = await client.put(
        f'/ops/trips/{trip.id}',
        headers={'Authorization': f'Bearer {token}'},
        json=update_data,
    )

    assert response.status_code == HTTPStatus.OK
    resp = response.json()

    assert resp['status'] == 'success'
    assert 'message' in resp
    assert 'data' in resp
    assert resp['data']['trig'] == 'NEW'


async def test_update_trip_returns_correct_message(client, trip, token):
    """Testa que a mensagem de sucesso está correta."""
    update_data = {
        'trig': 'upd',
        'active': True,
        'func': 'pil',
        'oper': 'op',
        'proj': 'kc-390',
        'data_op': '2020-01-15',
    }

    response = await client.put(
        f'/ops/trips/{trip.id}',
        headers={'Authorization': f'Bearer {token}'},
        json=update_data,
    )

    assert response.status_code == HTTPStatus.OK
    resp = response.json()

    assert resp['status'] == 'success'
    assert resp['message'] == 'Tripulante atualizado com sucesso'


async def test_update_trip_change_trig(client, trip, token):
    """Testa alteração do trigrama."""
    original_trig = trip.trig

    update_data = {
        'trig': 'xyz',
        'active': trip.active,
        'func': 'pil',
        'oper': 'op',
        'proj': 'kc-390',
        'data_op': '2020-01-15',
    }

    response = await client.put(
        f'/ops/trips/{trip.id}',
        headers={'Authorization': f'Bearer {token}'},
        json=update_data,
    )

    assert response.status_code == HTTPStatus.OK
    resp = response.json()

    assert resp['status'] == 'success'
    assert resp['data']['trig'] == 'XYZ'
    assert resp['data']['trig'] != original_trig


async def test_update_trip_change_active(client, trip, token):
    """Testa alteração do status ativo."""
    update_data = {
        'trig': trip.trig,
        'active': False,
        'func': 'pil',
        'oper': 'op',
        'proj': 'kc-390',
        'data_op': '2020-01-15',
    }

    response = await client.put(
        f'/ops/trips/{trip.id}',
        headers={'Authorization': f'Bearer {token}'},
        json=update_data,
    )

    assert response.status_code == HTTPStatus.OK
    resp = response.json()

    assert resp['status'] == 'success'
    assert resp['data']['active'] is False


async def test_update_trip_not_found(client, token):
    """Testa que retorna 404 para tripulante inexistente."""
    update_data = {
        'trig': 'abc',
        'active': True,
        'func': 'pil',
        'oper': 'op',
        'proj': 'kc-390',
        'data_op': '2020-01-15',
    }

    response = await client.put(
        '/ops/trips/99999',
        headers={'Authorization': f'Bearer {token}'},
        json=update_data,
    )

    assert response.status_code == HTTPStatus.NOT_FOUND
    resp = response.json()
    assert resp['status'] == 'error'
    assert resp['message'] == 'Tripulante não encontrado'


async def test_update_trip_duplicate_trig_same_uae_fails(
    client, session, trips, token
):
    """Testa que não permite trigrama duplicado na mesma UAE."""
    trip, other_trip = trips

    # Tenta atualizar trip para ter o mesmo trig de other_trip
    update_data = {
        'trig': other_trip.trig,
        'active': True,
        'func': 'pil',
        'oper': 'op',
        'proj': 'kc-390',
        'data_op': '2020-01-15',
    }

    response = await client.put(
        f'/ops/trips/{trip.id}',
        headers={'Authorization': f'Bearer {token}'},
        json=update_data,
    )

    assert response.status_code == HTTPStatus.BAD_REQUEST
    resp = response.json()
    assert resp['status'] == 'error'
    assert resp['message'] == 'Trigrama já registrado'


async def test_update_trip_same_trig_allowed(client, trip, token):
    """Testa que pode manter o mesmo trigrama (não é duplicata de si mesmo)."""
    update_data = {
        'trig': trip.trig,  # Mesmo trigrama
        'active': False,  # Muda apenas o active
        'func': 'pil',
        'oper': 'op',
        'proj': 'kc-390',
        'data_op': '2020-01-15',
    }

    response = await client.put(
        f'/ops/trips/{trip.id}',
        headers={'Authorization': f'Bearer {token}'},
        json=update_data,
    )

    assert response.status_code == HTTPStatus.OK
    resp = response.json()

    assert resp['status'] == 'success'
    assert resp['data']['trig'] == trip.trig
    assert resp['data']['active'] is False


async def test_update_trip_trig_too_short_fails(client, trip, token):
    """Testa que trigrama com menos de 3 caracteres falha."""
    update_data = {
        'trig': 'ab',  # Menos de 3 caracteres
        'active': True,
        'func': 'pil',
        'oper': 'op',
        'proj': 'kc-390',
        'data_op': '2020-01-15',
    }

    response = await client.put(
        f'/ops/trips/{trip.id}',
        headers={'Authorization': f'Bearer {token}'},
        json=update_data,
    )

    assert response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY


async def test_update_trip_trig_too_long_fails(client, trip, token):
    """Testa que trigrama com mais de 3 caracteres falha."""
    update_data = {
        'trig': 'abcd',  # Mais de 3 caracteres
        'active': True,
        'func': 'pil',
        'oper': 'op',
        'proj': 'kc-390',
        'data_op': '2020-01-15',
    }

    response = await client.put(
        f'/ops/trips/{trip.id}',
        headers={'Authorization': f'Bearer {token}'},
        json=update_data,
    )

    assert response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY


async def test_update_trip_missing_trig_fails(client, trip, token):
    """Testa que trig é obrigatório."""
    update_data = {
        'active': True,
        'func': 'pil',
        'oper': 'op',
        'proj': 'kc-390',
        'data_op': '2020-01-15',
    }

    response = await client.put(
        f'/ops/trips/{trip.id}',
        headers={'Authorization': f'Bearer {token}'},
        json=update_data,
    )

    assert response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY


async def test_update_trip_without_authentication_fails(client, trip):
    """Testa que o endpoint requer autenticação."""
    update_data = {
        'trig': 'abc',
        'active': True,
        'func': 'pil',
        'oper': 'op',
        'proj': 'kc-390',
        'data_op': '2020-01-15',
    }

    response = await client.put(f'/ops/trips/{trip.id}', json=update_data)

    assert response.status_code == HTTPStatus.UNAUTHORIZED


async def test_update_trip_without_permission_forbidden(
    client, session, trip, token_sem_perm
):
    """Sem grant trips.update na org ativa → 403, sem tocar no registro."""
    trig_antes = trip.trig
    response = await client.put(
        f'/ops/trips/{trip.id}',
        headers={'Authorization': f'Bearer {token_sem_perm}'},
        json={
            'trig': 'abc',
            'active': True,
            'func': 'pil',
            'oper': 'op',
            'proj': 'kc-390',
            'data_op': '2020-01-15',
        },
    )
    assert response.status_code == HTTPStatus.FORBIDDEN
    assert (await _reler(session, trip.id)).trig == trig_antes


async def test_update_trip_missing_active_org_fails(
    client, trip, token_sistema
):
    """Sem org ativa no token_sistema → 400."""
    response = await client.put(
        f'/ops/trips/{trip.id}',
        headers={'Authorization': f'Bearer {token_sistema}'},
        json={
            'trig': 'abc',
            'active': True,
            'func': 'pil',
            'oper': 'op',
            'proj': 'kc-390',
            'data_op': '2020-01-15',
        },
    )
    assert response.status_code == HTTPStatus.BAD_REQUEST


async def test_update_trip_cross_org_404(client, session, users, token):
    """Tripulante de outra org não é atualizável (escopo por uae) → 404."""
    _, other = users
    foreign = TripFactory(
        user_id=other.id, uae='1gt', trig='ZZZ', proj='c-130'
    )
    session.add(foreign)
    await session.commit()
    await session.refresh(foreign)

    response = await client.put(
        f'/ops/trips/{foreign.id}',
        headers={'Authorization': f'Bearer {token}'},
        json={
            'trig': 'zzz',
            'active': True,
            'func': 'pil',
            'oper': 'op',
            'proj': 'kc-390',
            'data_op': '2020-01-15',
        },
    )
    assert response.status_code == HTTPStatus.NOT_FOUND
    assert response.json()['message'] == 'Tripulante não encontrado'
    db = await _reler(session, foreign.id)
    assert (db.trig, db.proj, db.uae) == ('ZZZ', 'c-130', '1gt')


def _put_payload(**campos):
    return {
        'trig': 'abc',
        'active': True,
        'func': 'pil',
        'oper': 'op',
        'proj': 'kc-390',
        'data_op': '2020-01-15',
        **campos,
    }


async def _mk_trip(session, user, **campos):
    padrao = {
        'trig': 'AAA',
        'func': 'pil',
        'oper': 'op',
        'proj': 'kc-390',
        'data_op': date(2020, 1, 15),
    }
    trip = TripFactory(user_id=user.id, **{**padrao, **campos})
    session.add(trip)
    await session.commit()
    return trip


async def _reler(session, trip_id):
    return await session.get(Tripulante, trip_id, populate_existing=True)


async def _logs(session, trip_id):
    return list(
        await session.scalars(
            select(UserActionLog).where(
                UserActionLog.resource == 'ops.tripulantes',
                UserActionLog.resource_id == trip_id,
                UserActionLog.action == 'patch',
            )
        )
    )


async def test_update_trip_persiste_todos_os_campos_e_loga_o_diff(
    client, session, users, token
):
    user, _ = users
    trip = await _mk_trip(session, user)

    response = await client.put(
        f'/ops/trips/{trip.id}',
        headers={'Authorization': f'Bearer {token}'},
        json=_put_payload(
            trig='xyz', func='oe', oper='al', data_op=None, active=False
        ),
    )

    assert response.status_code == HTTPStatus.OK
    db = await _reler(session, trip.id)
    assert (db.trig, db.func, db.oper, db.data_op, db.active) == (
        'XYZ',
        'oe',
        'al',
        None,
        False,
    )
    assert db.uae == '11gt'
    (log,) = await _logs(session, trip.id)
    assert json.loads(log.before) == {
        'trig': 'AAA',
        'active': True,
        'func': 'pil',
        'oper': 'op',
        'data_op': '2020-01-15',
    }
    assert json.loads(log.after) == {
        'trig': 'XYZ',
        'active': False,
        'func': 'oe',
        'oper': 'al',
        'data_op': None,
    }


async def test_update_trip_identico_ao_persistido_nao_loga(
    client, session, users, token
):
    user, _ = users
    trip = await _mk_trip(session, user)

    response = await client.put(
        f'/ops/trips/{trip.id}',
        headers={'Authorization': f'Bearer {token}'},
        json=_put_payload(trig='aaa'),
    )

    assert response.status_code == HTTPStatus.OK
    assert await _logs(session, trip.id) == []


async def test_update_trip_funcao_nao_operada_400_e_preserva(
    client, session, users, token
):
    user, _ = users
    trip = await _mk_trip(session, user)

    response = await client.put(
        f'/ops/trips/{trip.id}',
        headers={'Authorization': f'Bearer {token}'},
        json=_put_payload(trig='bbb', func='zz'),
    )

    assert response.status_code == HTTPStatus.BAD_REQUEST
    assert response.json()['message'] == 'Função não operada pela organização'
    db = await _reler(session, trip.id)
    assert (db.trig, db.func) == ('AAA', 'pil')
    assert await _logs(session, trip.id) == []


async def test_update_trip_projeto_de_outra_org_400_e_preserva(
    client, session, users, token
):
    """'c-130' existe, mas só a '1gt' o opera."""
    user, _ = users
    trip = await _mk_trip(session, user)

    response = await client.put(
        f'/ops/trips/{trip.id}',
        headers={'Authorization': f'Bearer {token}'},
        json=_put_payload(trig='bbb', proj='c-130'),
    )

    assert response.status_code == HTTPStatus.BAD_REQUEST
    assert (
        response.json()['message']
        == 'Projeto não disponível para a organização'
    )
    db = await _reler(session, trip.id)
    assert (db.trig, db.proj) == ('AAA', 'kc-390')
    assert await _logs(session, trip.id) == []


async def test_update_trip_projeto_inexistente_400(
    client, session, users, token
):
    user, _ = users
    trip = await _mk_trip(session, user)

    response = await client.put(
        f'/ops/trips/{trip.id}',
        headers={'Authorization': f'Bearer {token}'},
        json=_put_payload(proj='nao-existe'),
    )

    assert response.status_code == HTTPStatus.BAD_REQUEST
    assert (
        response.json()['message']
        == 'Projeto não disponível para a organização'
    )


async def test_update_trip_projeto_de_simulador_400_e_preserva(
    client, session, users, token
):
    """'sim kc-390' é operado pela '11gt', mas é projeto de simulador."""
    user, _ = users
    trip = await _mk_trip(session, user)

    response = await client.put(
        f'/ops/trips/{trip.id}',
        headers={'Authorization': f'Bearer {token}'},
        json=_put_payload(trig='bbb', proj='sim kc-390'),
    )

    assert response.status_code == HTTPStatus.BAD_REQUEST
    assert (
        response.json()['message']
        == 'Projeto de simulador não pode ser atribuído a tripulante'
    )
    db = await _reler(session, trip.id)
    assert (db.trig, db.proj) == ('AAA', 'kc-390')
    assert await _logs(session, trip.id) == []


async def test_update_trip_trigrama_de_outra_org_nao_conflita(
    client, session, users, token
):
    user, other = users
    trip = await _mk_trip(session, user)
    session.add(
        TripFactory(user_id=other.id, uae='1gt', trig='NEW', proj='c-130')
    )
    await session.commit()

    response = await client.put(
        f'/ops/trips/{trip.id}',
        headers={'Authorization': f'Bearer {token}'},
        json=_put_payload(trig='new'),
    )

    assert response.status_code == HTTPStatus.OK
    assert (await _reler(session, trip.id)).trig == 'NEW'
