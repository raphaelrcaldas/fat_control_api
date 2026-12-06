"""
Testes para o endpoint GET /users/{user_id}/logs.

Histórico de auditoria de um usuário (aba histórico do cadastro). Substitui
a leitura do genérico `/logs/user-actions` (restrito a admin de sistema):
gate `users.view` **sem a exceção de dono** do `GET /users/{id}`, e escopo
pela org ativa (o contexto Sistema vê qualquer um).

Postura de token: `token` é admin e bypassa o gate, então serve ao caminho
feliz e ao escopo; a negação (403) exige `token_sem_perm`. O caso do dono sem
`users.view` é o que distingue este endpoint do `GET /users/{id}`.
"""

from datetime import datetime
from http import HTTPStatus

import pytest

from tests.factories import UserActionLogFactory, UserFactory

pytestmark = pytest.mark.anyio

RESOURCE = 'users'
EXPECTED_LOGS = 2


async def test_user_logs_retorna_so_o_historico_do_usuario(
    client, session, users, token
):
    """Devolve só os logs de `users` daquele usuário (autor pode ser outro)."""
    user, other_user = users

    proprios = [
        UserActionLogFactory(
            user_id=other_user.id,
            action='update',
            resource=RESOURCE,
            resource_id=user.id,
            before='{"nome_guerra": "A"}',
            after='{"nome_guerra": "B"}',
        ),
        # vínculo user<->role gravado por routers/security/roles.py
        UserActionLogFactory(
            user_id=other_user.id,
            action='create',
            resource=RESOURCE,
            resource_id=user.id,
            after='{"role_id": 2}',
        ),
    ]
    alheios = [
        # outro usuário
        UserActionLogFactory(
            user_id=user.id,
            action='update',
            resource=RESOURCE,
            resource_id=other_user.id,
        ),
        # mesmo id, outra entidade
        UserActionLogFactory(
            user_id=user.id,
            action='update',
            resource='ops.tripulantes',
            resource_id=user.id,
        ),
    ]
    session.add_all(proprios + alheios)
    await session.commit()

    response = await client.get(
        f'/users/{user.id}/logs',
        headers={'Authorization': f'Bearer {token}'},
    )

    assert response.status_code == HTTPStatus.OK
    resp = response.json()
    assert resp['status'] == 'success'
    data = resp['data']
    assert len(data) == EXPECTED_LOGS
    assert {item['id'] for item in data} == {log.id for log in proprios}
    for item in data:
        assert item['resource'] == RESOURCE
        assert item['resource_id'] == user.id
        assert item['user']['id'] == other_user.id
        assert 'nome_guerra' in item['user']
        # before/after seguem como string JSON (contrato do UserActionLogOut)
        assert item['before'] is None or isinstance(item['before'], str)
        assert item['after'] is None or isinstance(item['after'], str)


async def test_user_logs_ordem_timestamp_e_id_decrescentes(
    client, session, users, token
):
    """Ordena por `timestamp desc, id desc`."""
    user, _ = users

    antigo = UserActionLogFactory(
        user_id=user.id, resource=RESOURCE, resource_id=user.id
    )
    antigo.timestamp = datetime(2026, 1, 1, 10, 0, 0)
    recente = UserActionLogFactory(
        user_id=user.id, resource=RESOURCE, resource_id=user.id
    )
    recente.timestamp = datetime(2026, 1, 2, 10, 0, 0)
    empate_a = UserActionLogFactory(
        user_id=user.id, resource=RESOURCE, resource_id=user.id
    )
    empate_a.timestamp = datetime(2026, 1, 3, 10, 0, 0)
    empate_b = UserActionLogFactory(
        user_id=user.id, resource=RESOURCE, resource_id=user.id
    )
    empate_b.timestamp = datetime(2026, 1, 3, 10, 0, 0)
    session.add_all([antigo, recente, empate_a, empate_b])
    await session.commit()

    response = await client.get(
        f'/users/{user.id}/logs',
        headers={'Authorization': f'Bearer {token}'},
    )

    assert response.status_code == HTTPStatus.OK
    ids = [item['id'] for item in response.json()['data']]
    assert ids == [empate_b.id, empate_a.id, recente.id, antigo.id]


async def test_user_logs_sem_historico_devolve_lista_vazia(
    client, users, token
):
    """Usuário da org sem nenhum log: 200 com lista vazia."""
    _, other_user = users

    response = await client.get(
        f'/users/{other_user.id}/logs',
        headers={'Authorization': f'Bearer {token}'},
    )

    assert response.status_code == HTTPStatus.OK
    assert response.json()['data'] == []


async def test_user_logs_com_users_view_sem_ser_admin(
    client, session, users, user_with_view_permission, make_org_token
):
    """Quem tem `users.view` (role não-admin) lê o histórico de outro."""
    user, other_user = users
    session.add(
        UserActionLogFactory(
            user_id=user.id, resource=RESOURCE, resource_id=other_user.id
        )
    )
    await session.commit()
    token_view = await make_org_token(user_with_view_permission)

    response = await client.get(
        f'/users/{other_user.id}/logs',
        headers={'Authorization': f'Bearer {token_view}'},
    )

    assert response.status_code == HTTPStatus.OK
    assert len(response.json()['data']) == 1


async def test_user_logs_sem_permissao_403(client, users, token_sem_perm):
    """Sem `users.view` o histórico de outro usuário é negado."""
    _, other_user = users

    response = await client.get(
        f'/users/{other_user.id}/logs',
        headers={'Authorization': f'Bearer {token_sem_perm}'},
    )

    assert response.status_code == HTTPStatus.FORBIDDEN
    assert response.json()['message'] == ('Permissão negada: users.view')


async def test_user_logs_dono_sem_users_view_403(
    client, session, users, token_sem_perm
):
    """Sem exceção de dono: o próprio usuário sem `users.view` recebe 403.

    Diferente do `GET /users/{id}` (dono-ou-permissão): o histórico carrega
    `before`/`after` de cadastro e é mais restrito que o detalhe. Sem
    `users.view`, o dono não tem acesso à trilha do próprio cadastro, por
    decisão (o `user_id` do genérico filtra o AUTOR da ação, não o que
    outros fizeram no cadastro dele).
    """
    user, _ = users
    session.add(
        UserActionLogFactory(
            user_id=user.id, resource=RESOURCE, resource_id=user.id
        )
    )
    await session.commit()

    response = await client.get(
        f'/users/{user.id}/logs',
        headers={'Authorization': f'Bearer {token_sem_perm}'},
    )

    assert response.status_code == HTTPStatus.FORBIDDEN
    assert response.json()['message'] == ('Permissão negada: users.view')


async def test_user_logs_usuario_de_outra_org_404(client, session, token):
    """O gate autoriza a ação, não o alvo: usuário de outra org é 404."""
    outra_org = UserFactory(unidade='1gt')
    session.add(outra_org)
    await session.commit()
    await session.refresh(outra_org)
    session.add(
        UserActionLogFactory(
            user_id=outra_org.id, resource=RESOURCE, resource_id=outra_org.id
        )
    )
    await session.commit()

    response = await client.get(
        f'/users/{outra_org.id}/logs',
        headers={'Authorization': f'Bearer {token}'},
    )

    assert response.status_code == HTTPStatus.NOT_FOUND
    assert response.json()['message'] == 'Usuário não encontrado'


async def test_user_logs_contexto_sistema_ve_qualquer_org(
    client, session, token_sistema
):
    """Sem org ativa (contexto Sistema) não há escopo por unidade."""
    outra_org = UserFactory(unidade='1gt')
    session.add(outra_org)
    await session.commit()
    await session.refresh(outra_org)
    log = UserActionLogFactory(
        user_id=outra_org.id, resource=RESOURCE, resource_id=outra_org.id
    )
    session.add(log)
    await session.commit()

    response = await client.get(
        f'/users/{outra_org.id}/logs',
        headers={'Authorization': f'Bearer {token_sistema}'},
    )

    assert response.status_code == HTTPStatus.OK
    assert [item['id'] for item in response.json()['data']] == [log.id]


async def test_user_logs_inexistente_404(client, token):
    response = await client.get(
        '/users/99999999/logs',
        headers={'Authorization': f'Bearer {token}'},
    )

    assert response.status_code == HTTPStatus.NOT_FOUND
    assert response.json()['message'] == 'Usuário não encontrado'


async def test_user_logs_sem_token_401(client, users):
    user, _ = users

    response = await client.get(f'/users/{user.id}/logs')

    assert response.status_code == HTTPStatus.UNAUTHORIZED
