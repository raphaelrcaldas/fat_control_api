"""POST /auth/refresh_token revalida a org ativa do token.

O refresh não pode perpetuar um escopo que o usuário já perdeu: se o
vínculo da org do token sumiu, o token é reemitido na org que lhe resta
(a mesma regra do login), sem responder 403.
"""

import base64
from http import HTTPStatus

import pytest
from jwt import decode
from sqlalchemy import delete

from fcontrol_api.models.security.resources import UserRole
from fcontrol_api.security import settings
from tests.factories import TripFactory

pytestmark = pytest.mark.anyio


def _active_org(response):
    assert response.status_code == HTTPStatus.OK
    token = response.json()['data']['access_token']
    payload = decode(
        token,
        base64.urlsafe_b64decode(settings.SECRET_KEY + '========'),
        algorithms=[settings.ALGORITHM],
    )
    assert 'active_org' in payload
    return payload['active_org']


async def _refresh(client, token):
    return await client.post(
        '/auth/refresh_token', headers={'Authorization': f'Bearer {token}'}
    )


async def test_refresh_sem_vinculo_de_sistema_cai_na_org_restante(
    client, users, session, make_org_token
):
    """Admin só da '11gt' com token em contexto Sistema -> '11gt'."""
    user, _ = users
    session.add(UserRole(user_id=user.id, role_id=1, organizacao_id='11gt'))
    await session.commit()
    token = await make_org_token(user, active_org=None, ensure_role=False)

    response = await _refresh(client, token)

    assert _active_org(response) == '11gt'


async def test_refresh_com_vinculo_removido_cai_na_org_restante(
    client, users, session, make_org_token
):
    """Token da '1gt', vínculo da '1gt' removido -> reemite na '11gt'."""
    user, _ = users
    session.add_all([
        UserRole(user_id=user.id, role_id=1, organizacao_id='11gt'),
        UserRole(user_id=user.id, role_id=1, organizacao_id='1gt'),
    ])
    await session.commit()
    token = await make_org_token(user, active_org='1gt', ensure_role=False)
    await session.execute(
        delete(UserRole).where(
            UserRole.user_id == user.id, UserRole.organizacao_id == '1gt'
        )
    )
    await session.commit()

    response = await _refresh(client, token)

    assert _active_org(response) == '11gt'


async def test_refresh_de_admin_de_sistema_mantem_contexto_sistema(
    client, token_sistema
):
    response = await _refresh(client, token_sistema)

    assert _active_org(response) is None


async def test_refresh_com_vinculo_valido_mantem_a_org(client, token):
    response = await _refresh(client, token)

    assert _active_org(response) == '11gt'


async def test_refresh_fatbird_com_lotacao_ativa_mantem_a_sigla(
    client, users, session, make_org_token
):
    """No FatBird o acesso à org vem da lotação, não de `user_roles`."""
    user, _ = users
    session.add(TripFactory(user_id=user.id, uae='11gt', active=True))
    await session.commit()
    token = await make_org_token(
        user, active_org='11gt', client_id='fatbird', ensure_role=False
    )

    response = await _refresh(client, token)

    assert _active_org(response) == '11gt'


async def test_refresh_cai_no_contexto_sistema_se_resta_o_vinculo_de_sistema(
    client, users, session, make_org_token
):
    """Mesma prioridade do login: o vínculo de Sistema vem primeiro."""
    user, _ = users
    session.add_all([
        UserRole(user_id=user.id, role_id=1, organizacao_id=None),
        UserRole(user_id=user.id, role_id=1, organizacao_id='11gt'),
        UserRole(user_id=user.id, role_id=1, organizacao_id='1gt'),
    ])
    await session.commit()
    token = await make_org_token(user, active_org='1gt', ensure_role=False)
    await session.execute(
        delete(UserRole).where(
            UserRole.user_id == user.id, UserRole.organizacao_id == '1gt'
        )
    )
    await session.commit()

    response = await _refresh(client, token)

    assert _active_org(response) is None


async def test_refresh_de_token_sem_claim_cai_na_org_do_vinculo(
    client, users, session, make_token
):
    """Token sem a claim `active_org` vale como contexto Sistema."""
    user, _ = users
    session.add(UserRole(user_id=user.id, role_id=1, organizacao_id='11gt'))
    await session.commit()
    token = await make_token(user, ensure_role=False)

    response = await _refresh(client, token)

    assert _active_org(response) == '11gt'


async def test_refresh_fatbird_com_lotacao_desativada_cai_na_outra(
    client, users, session, make_org_token
):
    user, _ = users
    session.add_all([
        TripFactory(user_id=user.id, uae='11gt', active=False),
        TripFactory(user_id=user.id, uae='1gt', active=True),
    ])
    await session.commit()
    token = await make_org_token(
        user, active_org='11gt', client_id='fatbird', ensure_role=False
    )

    response = await _refresh(client, token)

    assert _active_org(response) == '1gt'
