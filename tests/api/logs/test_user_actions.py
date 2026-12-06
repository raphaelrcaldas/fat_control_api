"""
Testes para o endpoint GET /logs/user-actions.

Este endpoint lista logs de acoes de usuarios com filtros.
Requer autenticacao e atende so o admin de sistema (org ativa nula) ou o
proprio usuario lendo as proprias acoes (`user_id` igual ao dele). Historico
por entidade tem endpoint proprio, com o gate de cada dominio.
"""

from datetime import date, datetime
from http import HTTPStatus

import pytest

from fcontrol_api.models.security.resources import UserRole
from tests.factories import UserActionLogFactory

pytestmark = pytest.mark.anyio


async def test_list_user_actions_success(
    client, session, users, token_sistema, user_action_logs
):
    """Testa listagem de logs com sucesso."""
    response = await client.get(
        '/logs/user-actions',
        headers={'Authorization': f'Bearer {token_sistema}'},
    )

    assert response.status_code == HTTPStatus.OK
    resp = response.json()
    assert resp['status'] == 'success'
    data = resp['data']
    assert isinstance(data, list)
    assert len(data) >= 1

    # Verifica estrutura do retorno
    item = data[0]
    assert 'id' in item
    assert 'user' in item
    assert 'action' in item
    assert 'resource' in item
    assert 'timestamp' in item
    assert 'nome_guerra' in item['user']


async def test_list_user_actions_filter_by_user_id(
    client, users, token_sistema, user_action_logs
):
    """Testa filtro por user_id."""
    user, _ = users

    response = await client.get(
        f'/logs/user-actions?user_id={user.id}',
        headers={'Authorization': f'Bearer {token_sistema}'},
    )

    assert response.status_code == HTTPStatus.OK
    resp = response.json()
    assert resp['status'] == 'success'
    data = resp['data']

    # Todos os logs devem ser do usuario filtrado
    for log in data:
        assert log['user']['id'] == user.id


async def test_list_user_actions_filter_by_resource(
    client, token_sistema, user_action_logs
):
    """Testa filtro por resource."""
    response = await client.get(
        '/logs/user-actions?resource=users',
        headers={'Authorization': f'Bearer {token_sistema}'},
    )

    assert response.status_code == HTTPStatus.OK
    resp = response.json()
    assert resp['status'] == 'success'
    data = resp['data']

    # Todos os logs devem ser do resource filtrado
    for log in data:
        assert log['resource'] == 'users'


async def test_list_user_actions_filter_by_action(
    client, token_sistema, user_action_logs
):
    """Testa filtro por action."""
    response = await client.get(
        '/logs/user-actions?action=create',
        headers={'Authorization': f'Bearer {token_sistema}'},
    )

    assert response.status_code == HTTPStatus.OK
    resp = response.json()
    assert resp['status'] == 'success'
    data = resp['data']

    # Todos os logs devem ser da action filtrada
    for log in data:
        assert log['action'] == 'create'


async def test_list_user_actions_filter_by_resource_id(
    client, token_sistema, user_action_logs
):
    """Testa filtro por resource_id."""
    response = await client.get(
        '/logs/user-actions?resource_id=100',
        headers={'Authorization': f'Bearer {token_sistema}'},
    )

    assert response.status_code == HTTPStatus.OK
    resp = response.json()
    assert resp['status'] == 'success'
    data = resp['data']

    # Todos os logs devem ser do resource_id filtrado
    for log in data:
        assert log['resource_id'] == 100


async def test_list_user_actions_filter_by_start_date(
    client, session, users, token_sistema
):
    """Testa filtro por data inicial (start)."""
    user, _ = users

    # Cria um log (timestamp sera o momento da criacao)
    log = UserActionLogFactory(
        user_id=user.id,
        action='test_start',
        resource='test',
        resource_id=999,
    )
    session.add(log)
    await session.commit()

    # Filtra por hoje (deve excluir logs de ontem se timestamp < hoje)
    today = date.today().isoformat()

    response = await client.get(
        f'/logs/user-actions?start={today}',
        headers={'Authorization': f'Bearer {token_sistema}'},
    )

    assert response.status_code == HTTPStatus.OK
    resp = response.json()
    assert resp['status'] == 'success'
    data = resp['data']

    # Verifica que todos os logs retornados sao >= start
    for log in data:
        log_date = datetime.fromisoformat(
            log['timestamp'].replace('Z', '+00:00')
        ).date()
        assert log_date >= date.today()


async def test_list_user_actions_filter_by_end_date(
    client, session, users, token_sistema
):
    """Testa filtro por data final (end)."""
    user, _ = users

    # Cria um log
    log = UserActionLogFactory(
        user_id=user.id,
        action='test_end',
        resource='test',
        resource_id=998,
    )
    session.add(log)
    await session.commit()

    # Filtra por hoje
    today = date.today().isoformat()

    response = await client.get(
        f'/logs/user-actions?end={today}',
        headers={'Authorization': f'Bearer {token_sistema}'},
    )

    assert response.status_code == HTTPStatus.OK
    resp = response.json()
    assert resp['status'] == 'success'
    data = resp['data']

    # Verifica que todos os logs retornados sao <= end
    for log in data:
        log_date = datetime.fromisoformat(
            log['timestamp'].replace('Z', '+00:00')
        ).date()
        assert log_date <= date.today()


async def test_list_user_actions_filter_by_date_range(
    client, session, users, token_sistema
):
    """Testa filtro por intervalo de datas (start e end)."""
    user, _ = users

    # Cria um log
    log = UserActionLogFactory(
        user_id=user.id,
        action='test_range',
        resource='test',
        resource_id=997,
    )
    session.add(log)
    await session.commit()

    today = date.today().isoformat()

    response = await client.get(
        f'/logs/user-actions?start={today}&end={today}',
        headers={'Authorization': f'Bearer {token_sistema}'},
    )

    assert response.status_code == HTTPStatus.OK
    resp = response.json()
    assert resp['status'] == 'success'
    data = resp['data']

    # Verifica que todos os logs retornados estao no intervalo
    for log in data:
        log_date = datetime.fromisoformat(
            log['timestamp'].replace('Z', '+00:00')
        ).date()
        assert log_date == date.today()


async def test_list_user_actions_limit_25(
    client, session, users, token_sistema
):
    """Testa que o limite de 25 resultados e respeitado."""
    user, _ = users

    # Cria 30 logs
    logs = [
        UserActionLogFactory(
            user_id=user.id,
            action='test_limit',
            resource='test',
            resource_id=i,
        )
        for i in range(30)
    ]
    session.add_all(logs)
    await session.commit()

    response = await client.get(
        '/logs/user-actions',
        headers={'Authorization': f'Bearer {token_sistema}'},
    )

    assert response.status_code == HTTPStatus.OK
    resp = response.json()
    assert resp['status'] == 'success'
    data = resp['data']

    # Deve retornar no maximo 25 logs
    assert len(data) <= 25


async def test_list_user_actions_ordered_by_timestamp_desc(
    client, token_sistema, user_action_logs
):
    """Testa que os logs sao ordenados por timestamp decrescente."""
    response = await client.get(
        '/logs/user-actions',
        headers={'Authorization': f'Bearer {token_sistema}'},
    )

    assert response.status_code == HTTPStatus.OK
    resp = response.json()
    assert resp['status'] == 'success'
    data = resp['data']

    # Verifica ordenacao decrescente
    timestamps = [
        datetime.fromisoformat(log['timestamp'].replace('Z', '+00:00'))
        for log in data
    ]

    for i in range(len(timestamps) - 1):
        assert timestamps[i] >= timestamps[i + 1]


async def test_list_user_actions_combined_filters(
    client, users, token_sistema, user_action_logs
):
    """Testa multiplos filtros combinados."""
    user, _ = users

    response = await client.get(
        f'/logs/user-actions?user_id={user.id}&action=create',
        headers={'Authorization': f'Bearer {token_sistema}'},
    )

    assert response.status_code == HTTPStatus.OK
    resp = response.json()
    assert resp['status'] == 'success'
    data = resp['data']

    # Todos os logs devem atender ambos os filtros
    for log in data:
        assert log['user']['id'] == user.id
        assert log['action'] == 'create'


async def test_list_user_actions_no_results(client, token_sistema):
    """Testa filtro que nao retorna resultados."""
    response = await client.get(
        '/logs/user-actions?user_id=999999',
        headers={'Authorization': f'Bearer {token_sistema}'},
    )

    assert response.status_code == HTTPStatus.OK
    resp = response.json()
    assert resp['status'] == 'success'
    assert resp['data'] == []


async def test_list_user_actions_without_token(client):
    """Testa que requisicao sem token_sistema falha."""
    response = await client.get('/logs/user-actions')

    assert response.status_code == HTTPStatus.UNAUTHORIZED


# --- Gate: admin de sistema OU proprio historico (senao 403) ---


async def test_list_user_actions_admin_do_tenant_403(
    client, user_action_logs, token
):
    """Admin da org (org ativa preenchida) nao e admin de sistema."""
    response = await client.get(
        '/logs/user-actions',
        headers={'Authorization': f'Bearer {token}'},
    )

    assert response.status_code == HTTPStatus.FORBIDDEN
    assert response.json()['message'] == 'SCOPE_FORBIDDEN'


async def test_list_user_actions_sem_permissao_403(
    client, user_action_logs, token_sem_perm
):
    """Sem user_id e sem ser admin de sistema: 403."""
    response = await client.get(
        '/logs/user-actions',
        headers={'Authorization': f'Bearer {token_sem_perm}'},
    )

    assert response.status_code == HTTPStatus.FORBIDDEN
    assert response.json()['message'] == 'SCOPE_FORBIDDEN'


async def test_list_user_actions_user_id_de_outro_403(
    client, users, user_action_logs, token_sem_perm
):
    """Consultar as acoes de outro usuario exige admin de sistema."""
    _, other_user = users

    response = await client.get(
        f'/logs/user-actions?user_id={other_user.id}',
        headers={'Authorization': f'Bearer {token_sem_perm}'},
    )

    assert response.status_code == HTTPStatus.FORBIDDEN


async def test_list_user_actions_filtro_de_entidade_sem_user_id_403(
    client, user_action_logs, token_sem_perm
):
    """Historico por entidade nao passa mais pelo generico."""
    response = await client.get(
        '/logs/user-actions?resource=users&resource_id=100',
        headers={'Authorization': f'Bearer {token_sem_perm}'},
    )

    assert response.status_code == HTTPStatus.FORBIDDEN


async def test_list_user_actions_proprio_historico_sem_permissao(
    client, users, user_action_logs, token_sem_perm
):
    """O proprio usuario le as proprias acoes sem permissao alguma."""
    user, _ = users

    response = await client.get(
        f'/logs/user-actions?user_id={user.id}',
        headers={'Authorization': f'Bearer {token_sem_perm}'},
    )

    assert response.status_code == HTTPStatus.OK
    data = response.json()['data']
    assert len(data) >= 1
    for log in data:
        assert log['user']['id'] == user.id


async def test_list_user_actions_proprio_user_id_com_filtro_de_entidade(
    client, session, users, token_sem_perm
):
    """O atalho do dono nao abre a trilha alheia combinado a outros filtros.

    `user_id` proprio + `resource` + `resource_id` sobre uma entidade com
    logs do proprio usuario E de outro autor: so voltam as linhas do proprio.
    """
    user, other_user = users
    proprio = UserActionLogFactory(
        user_id=user.id, action='update', resource='users', resource_id=777
    )
    alheio = UserActionLogFactory(
        user_id=other_user.id,
        action='update',
        resource='users',
        resource_id=777,
    )
    session.add_all([proprio, alheio])
    await session.commit()

    response = await client.get(
        f'/logs/user-actions?user_id={user.id}&resource=users&resource_id=777',
        headers={'Authorization': f'Bearer {token_sem_perm}'},
    )

    assert response.status_code == HTTPStatus.OK
    data = response.json()['data']
    assert [log['id'] for log in data] == [proprio.id]
    assert data[0]['user']['id'] == user.id


async def test_list_user_actions_role_nao_admin_sem_org_403(
    client, session, users, user_action_logs, make_org_token
):
    """Role NAO admin com `organizacao_id` NULL nao e admin de sistema.

    Contexto Sistema (org ativa nula) e vinculo sem org, mas a role e a
    'user' (id 2): `is_system_admin` exige a role `admin`.
    """
    _, other_user = users
    session.add(
        UserRole(user_id=other_user.id, role_id=2, organizacao_id=None)
    )
    await session.commit()
    token_nao_admin = await make_org_token(
        other_user, active_org=None, ensure_role=False
    )

    response = await client.get(
        '/logs/user-actions',
        headers={'Authorization': f'Bearer {token_nao_admin}'},
    )

    assert response.status_code == HTTPStatus.FORBIDDEN
    assert response.json()['message'] == 'SCOPE_FORBIDDEN'
