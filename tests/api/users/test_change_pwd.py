"""
Testes para o endpoint POST /users/change-pwd.

Este endpoint permite que um usuário autenticado mude sua própria senha.
"""

import json
from http import HTTPStatus

import pytest
from sqlalchemy.future import select

from fcontrol_api.models.security.logs import UserActionLog
from fcontrol_api.models.shared.users import User
from fcontrol_api.security import create_access_token, verify_password

pytestmark = pytest.mark.anyio

MSG_SENHA_JA_DEFINIDA = (
    'A senha já foi definida. Entre novamente com ela ou peça a '
    'redefinição ao administrador.'
)


def _token_primeiro_acesso(user_id: int) -> str:
    return create_access_token({
        'user_id': user_id,
        'app_client': 'test-client',
        'first_login': True,
    })


async def test_change_pwd_success(client, token, users, session):
    """
    Testa que um usuário pode mudar sua própria senha com sucesso.
    """
    user, _ = users
    user.first_login = True
    await session.commit()

    response = await client.post(
        '/users/change-pwd',
        headers={'Authorization': f'Bearer {token}'},
        json={'new_pwd': 'NewPass123!'},
    )

    assert response.status_code == HTTPStatus.OK
    resp = response.json()
    assert resp['status'] == 'success'
    assert resp['message'] == 'Senha alterada com sucesso'

    # Verifica que a senha foi alterada no banco
    await session.refresh(user)
    db_user = await session.scalar(select(User).where(User.id == user.id))

    assert db_user is not None
    assert verify_password('NewPass123!', db_user.password)
    assert db_user.first_login is False


async def test_change_pwd_updates_first_login_flag(
    client, token, users, session
):
    """
    Testa que o flag first_login é atualizado para False.
    """
    user, _ = users
    user.first_login = True
    await session.commit()

    response = await client.post(
        '/users/change-pwd',
        headers={'Authorization': f'Bearer {token}'},
        json={'new_pwd': 'NewPass123!'},
    )

    assert response.status_code == HTTPStatus.OK

    # Verifica que first_login foi atualizado
    await session.refresh(user)
    assert user.first_login is False

    log = await session.scalar(
        select(UserActionLog)
        .where(
            UserActionLog.resource == 'users',
            UserActionLog.resource_id == user.id,
            UserActionLog.action == 'change-pwd',
        )
        .order_by(UserActionLog.id.desc())
    )

    assert log is not None
    assert json.loads(log.before) == {'first_login': True}
    assert json.loads(log.after) == {'first_login': False}
    assert 'password' not in log.before
    assert 'password' not in log.after


async def test_change_pwd_apos_primeiro_acesso_forbidden(
    client, users, session
):
    """Vale a flag do banco: o token ainda diz first_login, o banco não."""
    user, _ = users
    user.first_login = False
    await session.commit()
    hash_antes = user.password
    token = _token_primeiro_acesso(user.id)

    response = await client.post(
        '/users/change-pwd',
        headers={'Authorization': f'Bearer {token}'},
        json={'new_pwd': 'NewPass123!'},
    )

    assert response.status_code == HTTPStatus.FORBIDDEN
    assert response.json()['message'] == MSG_SENHA_JA_DEFINIDA

    await session.refresh(user)
    assert user.password == hash_antes

    log = await session.scalar(
        select(UserActionLog).where(
            UserActionLog.resource == 'users',
            UserActionLog.resource_id == user.id,
            UserActionLog.action == 'change-pwd',
        )
    )
    assert log is None


async def test_change_pwd_segunda_troca_forbidden(client, users, session):
    """O mesmo token não troca a senha duas vezes."""
    user, _ = users
    user.first_login = True
    await session.commit()
    token = _token_primeiro_acesso(user.id)
    headers = {'Authorization': f'Bearer {token}'}

    primeira = await client.post(
        '/users/change-pwd',
        headers=headers,
        json={'new_pwd': 'NewPass123!'},
    )
    segunda = await client.post(
        '/users/change-pwd',
        headers=headers,
        json={'new_pwd': 'OtherPass456!'},
    )

    assert primeira.status_code == HTTPStatus.OK
    assert segunda.status_code == HTTPStatus.FORBIDDEN
    assert segunda.json()['message'] == MSG_SENHA_JA_DEFINIDA

    await session.refresh(user)
    assert verify_password('NewPass123!', user.password)


async def test_change_pwd_without_token_fails(client):
    """
    Testa que requisição sem token é rejeitada.
    """
    response = await client.post(
        '/users/change-pwd',
        json={'new_pwd': 'NewPass123!'},
    )

    assert response.status_code == HTTPStatus.UNAUTHORIZED


async def test_change_pwd_with_invalid_token_fails(client):
    """
    Testa que requisição com token inválido é rejeitada.
    """
    response = await client.post(
        '/users/change-pwd',
        headers={'Authorization': 'Bearer invalid-token'},
        json={'new_pwd': 'NewPass123!'},
    )

    assert response.status_code == HTTPStatus.UNAUTHORIZED


async def test_change_pwd_with_missing_new_pwd_fails(client, token):
    """
    Testa que requisição sem new_pwd é rejeitada.
    """
    response = await client.post(
        '/users/change-pwd',
        headers={'Authorization': f'Bearer {token}'},
        json={},
    )

    assert response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY
