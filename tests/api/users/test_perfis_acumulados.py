"""`GET /users/me` de quem acumula perfis."""

from http import HTTPStatus

import pytest

from fcontrol_api.models.security.resources import UserRole

pytestmark = pytest.mark.anyio


async def _me(client, token):
    response = await client.get(
        '/users/me', headers={'Authorization': f'Bearer {token}'}
    )
    assert response.status_code == HTTPStatus.OK
    return response.json()['data']


async def test_me_uma_entrada_por_org_e_perfis_so_da_ativa(
    client, session, users, make_org_token
):
    _, other = users
    session.add_all([
        UserRole(user_id=other.id, role_id=3, organizacao_id='11gt'),
        UserRole(user_id=other.id, role_id=2, organizacao_id='11gt'),
        UserRole(user_id=other.id, role_id=1, organizacao_id='1gt'),
    ])
    await session.commit()

    data = await _me(client, await make_org_token(other, active_org='11gt'))

    assert data['roles'] == ['user', 'viewer']
    assert data['role'] == 'user'
    assert [(o['organizacao_id'], o['role']) for o in data['orgs']] == [
        ('11gt', 'user, viewer'),
        ('1gt', 'admin'),
    ]


async def test_me_role_legado_prioriza_admin(
    client, session, users, make_org_token
):
    _, other = users
    session.add_all([
        UserRole(user_id=other.id, role_id=2, organizacao_id='11gt'),
        UserRole(user_id=other.id, role_id=1, organizacao_id='11gt'),
    ])
    await session.commit()

    data = await _me(client, await make_org_token(other, active_org='11gt'))

    assert data['roles'] == ['admin', 'user']
    assert data['role'] == 'admin'


async def test_me_sem_vinculo_traz_lista_vazia(client, users, make_token):
    user, _ = users

    data = await _me(client, await make_token(user, ensure_role=False))

    assert data['roles'] == []
    assert data['role'] is None
