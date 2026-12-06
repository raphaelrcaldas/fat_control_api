"""Testes de `GET /ops/trips/user-ids`.

Devolve os `user_id` de todos os tripulantes da org ativa (ativos e
inativos: a rota não filtra por situação). O gate de `view` (403) e o 401
estão em `test_read_trips.py`; aqui ficam o conteúdo, o escopo por org e o
acesso por permissão granular.
"""

from http import HTTPStatus

import pytest

from tests.factories import TripFactory, UserFactory

pytestmark = pytest.mark.anyio

URL = '/ops/trips/user-ids'


def _auth(token):
    return {'Authorization': f'Bearer {token}'}


async def _mk_trip(session, *, uae='11gt', active=True):
    user = UserFactory(unidade=uae)
    session.add(user)
    await session.flush()
    session.add(
        TripFactory(
            user_id=user.id,
            uae=uae,
            active=active,
            proj='kc-390' if uae == '11gt' else 'c-130',
        )
    )
    await session.commit()
    return user


async def test_user_ids_devolve_so_os_da_org_ativa(client, session, token):
    a = await _mk_trip(session)
    b = await _mk_trip(session)
    alheio = await _mk_trip(session, uae='1gt')

    response = await client.get(URL, headers=_auth(token))

    assert response.status_code == HTTPStatus.OK
    ids = response.json()['data']
    assert sorted(ids) == sorted([a.id, b.id])
    assert alheio.id not in ids


async def test_user_ids_inclui_vinculos_inativos(client, session, token):
    ativo = await _mk_trip(session)
    inativo = await _mk_trip(session, active=False)

    response = await client.get(URL, headers=_auth(token))

    assert response.status_code == HTTPStatus.OK
    assert sorted(response.json()['data']) == sorted([ativo.id, inativo.id])


async def test_user_ids_org_sem_tripulantes_devolve_lista_vazia(
    client, session, token
):
    await _mk_trip(session, uae='1gt')

    response = await client.get(URL, headers=_auth(token))

    assert response.status_code == HTTPStatus.OK
    assert response.json()['data'] == []


async def test_user_ids_sem_org_ativa_400(client, token_sistema):
    response = await client.get(URL, headers=_auth(token_sistema))

    assert response.status_code == HTTPStatus.BAD_REQUEST


async def test_user_ids_com_permissao_view_nao_admin(
    client, session, users, conceder, make_org_token
):
    """Um vínculo não-admin com `ops.tripulantes.view` passa pelo gate."""
    _, other = users
    await conceder(other, 'ops.tripulantes', 'view')
    alvo = await _mk_trip(session)
    tok = await make_org_token(other, active_org='11gt')

    response = await client.get(URL, headers=_auth(tok))

    assert response.status_code == HTTPStatus.OK
    assert response.json()['data'] == [alvo.id]
