"""
Testes para o endpoint GET /ops/trips/{id}/logs.

Histórico de auditoria de um tripulante. Substitui a leitura do genérico
`/logs/user-actions` (restrito a admin de sistema) pela porta do domínio:
mesmo gate do detalhe (`ops.tripulantes.view`) e mesmo escopo (tripulante da
org ativa; fora dela, 404).

Postura de token: caminho feliz com `token` (admin na org); `token_sem_perm`
só no teste de 403, onde o 403 é o assert.
"""

from datetime import datetime
from http import HTTPStatus

import pytest

from fcontrol_api.models.security.resources import (
    Permissions,
    Resources,
    RolePermissions,
    Roles,
    UserRole,
)
from tests.factories import TripFactory, UserActionLogFactory

pytestmark = pytest.mark.anyio

RESOURCE = 'ops.tripulantes'
EXPECTED_LOGS = 2


@pytest.fixture
async def token_view(users, session, make_org_token):
    """Token NÃO admin com `ops.tripulantes.view` na '11gt'.

    Prova que o gate libera por permissão, e não só pelo bypass de admin.
    """
    user, _ = users

    res = Resources(name=RESOURCE, description='Tripulantes')
    session.add(res)
    await session.flush()

    perm = Permissions(resource_id=res.id, name='view', description='ver')
    session.add(perm)
    await session.flush()

    role = Roles(name='leitor_trips', description='Lê tripulantes')
    session.add(role)
    await session.flush()

    session.add(RolePermissions(role_id=role.id, permission_id=perm.id))
    session.add(
        UserRole(user_id=user.id, role_id=role.id, organizacao_id='11gt')
    )
    await session.commit()

    return await make_org_token(user)


async def test_trip_logs_retorna_so_o_historico_do_tripulante(
    client, session, users, trips, token
):
    """Devolve só os logs de `ops.tripulantes` daquele tripulante."""
    user, _ = users
    trip, other_trip = trips

    proprio = [
        UserActionLogFactory(
            user_id=user.id,
            action='create',
            resource=RESOURCE,
            resource_id=trip.id,
            after='{"trig": "AAA"}',
        ),
        UserActionLogFactory(
            user_id=user.id,
            action='update',
            resource=RESOURCE,
            resource_id=trip.id,
            before='{"trig": "AAA"}',
            after='{"trig": "BBB"}',
        ),
    ]
    alheios = [
        # outro tripulante
        UserActionLogFactory(
            user_id=user.id,
            action='update',
            resource=RESOURCE,
            resource_id=other_trip.id,
        ),
        # mesmo id, outra entidade
        UserActionLogFactory(
            user_id=user.id,
            action='update',
            resource='ops.indisp',
            resource_id=trip.id,
        ),
    ]
    session.add_all(proprio + alheios)
    await session.commit()

    response = await client.get(
        f'/ops/trips/{trip.id}/logs',
        headers={'Authorization': f'Bearer {token}'},
    )

    assert response.status_code == HTTPStatus.OK
    resp = response.json()
    assert resp['status'] == 'success'
    data = resp['data']
    assert {item['id'] for item in data} == {log.id for log in proprio}
    assert len(data) == EXPECTED_LOGS
    for item in data:
        assert item['resource'] == RESOURCE
        assert item['resource_id'] == trip.id
        assert item['user']['id'] == user.id
        # before/after seguem como string JSON (contrato do UserActionLogOut)
        assert item['before'] is None or isinstance(item['before'], str)
        assert item['after'] is None or isinstance(item['after'], str)


async def test_trip_logs_ordem_timestamp_e_id_decrescentes(
    client, session, users, trips, token
):
    """Ordena por `timestamp desc, id desc`."""
    user, _ = users
    trip, _ = trips

    antigo = UserActionLogFactory(
        user_id=user.id, resource=RESOURCE, resource_id=trip.id
    )
    antigo.timestamp = datetime(2026, 1, 1, 10, 0, 0)
    recente = UserActionLogFactory(
        user_id=user.id, resource=RESOURCE, resource_id=trip.id
    )
    recente.timestamp = datetime(2026, 1, 2, 10, 0, 0)
    empate_a = UserActionLogFactory(
        user_id=user.id, resource=RESOURCE, resource_id=trip.id
    )
    empate_a.timestamp = datetime(2026, 1, 3, 10, 0, 0)
    empate_b = UserActionLogFactory(
        user_id=user.id, resource=RESOURCE, resource_id=trip.id
    )
    empate_b.timestamp = datetime(2026, 1, 3, 10, 0, 0)
    session.add_all([antigo, recente, empate_a, empate_b])
    await session.commit()

    response = await client.get(
        f'/ops/trips/{trip.id}/logs',
        headers={'Authorization': f'Bearer {token}'},
    )

    assert response.status_code == HTTPStatus.OK
    ids = [item['id'] for item in response.json()['data']]
    assert ids == [empate_b.id, empate_a.id, recente.id, antigo.id]


async def test_trip_logs_sem_historico_devolve_lista_vazia(
    client, trips, token
):
    """Tripulante da org sem nenhum log: 200 com lista vazia."""
    trip, _ = trips

    response = await client.get(
        f'/ops/trips/{trip.id}/logs',
        headers={'Authorization': f'Bearer {token}'},
    )

    assert response.status_code == HTTPStatus.OK
    assert response.json()['data'] == []


async def test_trip_logs_com_view_sem_ser_admin(
    client, session, users, trips, token_view
):
    """Quem tem `ops.tripulantes.view` (role não-admin) lê o histórico."""
    user, _ = users
    trip, _ = trips
    session.add(
        UserActionLogFactory(
            user_id=user.id, resource=RESOURCE, resource_id=trip.id
        )
    )
    await session.commit()

    response = await client.get(
        f'/ops/trips/{trip.id}/logs',
        headers={'Authorization': f'Bearer {token_view}'},
    )

    assert response.status_code == HTTPStatus.OK
    assert len(response.json()['data']) == 1


async def test_trip_logs_sem_permissao_403(client, trips, token_sem_perm):
    """Sem `ops.tripulantes.view` o histórico é negado."""
    trip, _ = trips

    response = await client.get(
        f'/ops/trips/{trip.id}/logs',
        headers={'Authorization': f'Bearer {token_sem_perm}'},
    )

    assert response.status_code == HTTPStatus.FORBIDDEN
    assert response.json()['message'] == (
        'Permissão negada: ops.tripulantes.view'
    )


async def test_trip_logs_tripulante_de_outra_org_404(
    client, session, users, token
):
    """O gate autoriza a ação, não o alvo: tripulante de outra org é 404."""
    user, other_user = users
    trip_outra_org = TripFactory(user_id=other_user.id, uae='1gt')
    session.add(trip_outra_org)
    await session.commit()
    await session.refresh(trip_outra_org)

    session.add(
        UserActionLogFactory(
            user_id=user.id,
            resource=RESOURCE,
            resource_id=trip_outra_org.id,
        )
    )
    await session.commit()

    response = await client.get(
        f'/ops/trips/{trip_outra_org.id}/logs',
        headers={'Authorization': f'Bearer {token}'},
    )

    assert response.status_code == HTTPStatus.NOT_FOUND
    assert response.json()['message'] == 'Tripulante não encontrado'


async def test_trip_logs_inexistente_404(client, token):
    response = await client.get(
        '/ops/trips/99999999/logs',
        headers={'Authorization': f'Bearer {token}'},
    )

    assert response.status_code == HTTPStatus.NOT_FOUND
    assert response.json()['message'] == 'Tripulante não encontrado'


async def test_trip_logs_sem_token_401(client, trips):
    trip, _ = trips

    response = await client.get(f'/ops/trips/{trip.id}/logs')

    assert response.status_code == HTTPStatus.UNAUTHORIZED
