"""Quem perdeu o vínculo de Sistema não mantém bypass no contexto Sistema.

Cenário: o usuário é admin só da '11gt' (não há `UserRole` com
`organizacao_id` NULL) e carrega um token com `active_org=None`, como o de
quem foi admin de Sistema e teve o vínculo revogado. Sem vínculo na org
ativa (aqui, nenhuma) a role resolve nula: não há fallback para o vínculo de
outra unidade, que emprestaria o bypass de admin.
"""

from http import HTTPStatus

import pytest
from sqlalchemy.future import select

from fcontrol_api.models.security.resources import UserRole
from tests.factories import UserFactory

pytestmark = pytest.mark.anyio


@pytest.fixture
async def admin_so_da_unidade(users, session, make_org_token):
    """Admin apenas da '11gt' + token em contexto Sistema (sem org ativa)."""
    user, _ = users
    session.add(UserRole(user_id=user.id, role_id=1, organizacao_id='11gt'))
    await session.commit()
    sistema = await session.scalar(
        select(UserRole).where(
            UserRole.user_id == user.id, UserRole.organizacao_id.is_(None)
        )
    )
    assert sistema is None
    token = await make_org_token(user, active_org=None, ensure_role=False)
    return user, token


@pytest.fixture
async def militar_de_outra_org(session):
    militar = UserFactory(unidade='1gt')
    session.add(militar)
    await session.commit()
    await session.refresh(militar)
    return militar


async def test_listar_users_em_contexto_sistema_sem_vinculo_de_sistema(
    client, admin_so_da_unidade, militar_de_outra_org
):
    _, token = admin_so_da_unidade

    response = await client.get(
        '/users/', headers={'Authorization': f'Bearer {token}'}
    )

    assert response.status_code == HTTPStatus.FORBIDDEN
    assert response.json()['message'] == 'Permissão negada: users.view'


async def test_logs_de_user_de_outra_org_sem_vinculo_de_sistema(
    client, admin_so_da_unidade, militar_de_outra_org
):
    _, token = admin_so_da_unidade

    response = await client.get(
        f'/users/{militar_de_outra_org.id}/logs',
        headers={'Authorization': f'Bearer {token}'},
    )

    assert response.status_code == HTTPStatus.FORBIDDEN
    assert response.json()['message'] == 'Permissão negada: users.view'


async def test_get_user_de_outra_org_sem_vinculo_de_sistema(
    client, admin_so_da_unidade, militar_de_outra_org
):
    _, token = admin_so_da_unidade

    response = await client.get(
        f'/users/{militar_de_outra_org.id}',
        headers={'Authorization': f'Bearer {token}'},
    )

    assert response.status_code == HTTPStatus.FORBIDDEN
    assert response.json()['message'] == 'Permissão negada: users.view'


async def test_users_me_sem_vinculo_na_org_ativa_tem_role_nula(
    client, admin_so_da_unidade
):
    _, token = admin_so_da_unidade

    response = await client.get(
        '/users/me', headers={'Authorization': f'Bearer {token}'}
    )

    assert response.status_code == HTTPStatus.OK
    data = response.json()['data']
    assert data['role'] is None
    assert data['permissions'] == []
    assert data['active_org'] is None


async def test_admin_de_sistema_legitimo_continua_lendo_users(
    client, token_sistema, militar_de_outra_org
):
    """Contraprova: com vínculo de Sistema de verdade, o acesso segue."""
    response = await client.get(
        f'/users/{militar_de_outra_org.id}/logs',
        headers={'Authorization': f'Bearer {token_sistema}'},
    )

    assert response.status_code == HTTPStatus.OK


async def test_vinculo_de_sistema_nao_admin_com_grant_le_outra_org(
    client,
    session,
    user_with_view_permission,
    make_token,
    militar_de_outra_org,
):
    """Contraprova: no contexto Sistema vale o grant do vínculo de Sistema,
    mesmo sem ser admin."""
    vinculo = await session.scalar(
        select(UserRole).where(
            UserRole.user_id == user_with_view_permission.id
        )
    )
    vinculo.organizacao_id = None
    await session.commit()
    token = await make_token(user_with_view_permission)

    response = await client.get(
        f'/users/{militar_de_outra_org.id}',
        headers={'Authorization': f'Bearer {token}'},
    )

    assert response.status_code == HTTPStatus.OK
