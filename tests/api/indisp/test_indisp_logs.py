"""Testes para GET /indisp/{id}/logs (histórico de auditoria).

O gate é MAIS restrito que o do `GET /indisp/{id}`: o detalhe é aberto
(o FatBird consome com token sem role), mas o histórico traz quem alterou e
o antes/depois. Só o dono ou quem tem 'ops.indisp.view' na org ativa lê.

O escopo vem da QUERY (join com `Tripulante.uae == active_org`): fora dele
a resposta é 404, nunca lista vazia, e `deleted_at` não entra no filtro.
"""

import json
from http import HTTPStatus

import pytest

from fcontrol_api.models.security.logs import UserActionLog
from fcontrol_api.models.security.resources import (
    Permissions,
    Resources,
    RolePermissions,
    Roles,
    UserRole,
)
from fcontrol_api.security import create_access_token
from tests.factories import IndispFactory, TripFactory, UserFactory

pytestmark = pytest.mark.anyio

RESOURCE = 'ops.indisp'


def _auth(token):
    return {'Authorization': f'Bearer {token}'}


def _fatbird_token_sem_role(user, active_org='11gt'):
    """Token forjado sem role, no formato que o FatBird emite.

    Não usa `make_org_token`/`token_sem_perm`: eles injetam role admin
    quando o usuário não tem nenhuma, o que mascararia o caso do dono.
    """
    return create_access_token(
        data={
            'sub': f'tripulante {user.id}',
            'user_id': user.id,
            'app_client': 'fatbird',
            'active_org': active_org,
        }
    )


async def _add_log(session, user_id, resource_id, action, resource=RESOURCE):
    """Grava um log e commita (cada commit tem o seu `timestamp`)."""
    session.add(
        UserActionLog(
            user_id=user_id,
            action=action,
            resource=resource,
            resource_id=resource_id,
            before=json.dumps({'obs': 'antes'}),
            after=json.dumps({'obs': 'depois'}),
        )
    )
    await session.commit()


@pytest.fixture
async def token_view(users, session, make_org_token):
    """Token NÃO admin com `ops.indisp.view` na '11gt'.

    Prova que o gate libera por permissão, e não só pelo bypass de admin.
    """
    user, _ = users

    res = Resources(name=RESOURCE, description='Indisponibilidades')
    session.add(res)
    await session.flush()

    perm = Permissions(resource_id=res.id, name='view', description='ver')
    session.add(perm)
    await session.flush()

    role = Roles(name='leitor_indisp', description='Lê indisponibilidades')
    session.add(role)
    await session.flush()

    session.add(RolePermissions(role_id=role.id, permission_id=perm.id))
    session.add(
        UserRole(user_id=user.id, role_id=role.id, organizacao_id='11gt')
    )
    await session.commit()

    return await make_org_token(user)


async def test_admin_le_historico_em_ordem_desc(
    client, session, users, indisp, token
):
    user, _ = users
    await _add_log(session, user.id, indisp.id, 'create')
    await _add_log(session, user.id, indisp.id, 'patch')
    await _add_log(session, user.id, indisp.id, 'delete')

    response = await client.get(
        f'/indisp/{indisp.id}/logs', headers=_auth(token)
    )

    assert response.status_code == HTTPStatus.OK
    resp = response.json()
    assert resp['status'] == 'success'
    assert [log['action'] for log in resp['data']] == [
        'delete',
        'patch',
        'create',
    ]
    primeiro = resp['data'][0]
    assert primeiro['resource'] == RESOURCE
    assert primeiro['resource_id'] == indisp.id
    # `before`/`after` seguem como string JSON.
    assert isinstance(primeiro['before'], str)
    assert json.loads(primeiro['after']) == {'obs': 'depois'}


async def test_so_traz_logs_da_propria_indisp(
    client, session, users, indisp, token
):
    """Log de outra indisp e de outro recurso (mesmo id) não entra."""
    user, other_user = users
    outra = IndispFactory(user_id=other_user.id, created_by=user.id)
    session.add(outra)
    await session.commit()
    await session.refresh(outra)

    await _add_log(session, user.id, indisp.id, 'create')
    await _add_log(session, user.id, outra.id, 'patch')
    await _add_log(
        session, user.id, indisp.id, 'update', resource='ops.tripulantes'
    )

    response = await client.get(
        f'/indisp/{indisp.id}/logs', headers=_auth(token)
    )

    assert response.status_code == HTTPStatus.OK
    assert [log['action'] for log in response.json()['data']] == ['create']


async def test_sem_logs_devolve_lista_vazia(client, indisp, token):
    response = await client.get(
        f'/indisp/{indisp.id}/logs', headers=_auth(token)
    )

    assert response.status_code == HTTPStatus.OK
    assert response.json()['data'] == []


async def test_quem_tem_view_sem_ser_admin_le(
    client, session, users, indisp, token_view
):
    user, _ = users
    await _add_log(session, user.id, indisp.id, 'create')

    response = await client.get(
        f'/indisp/{indisp.id}/logs', headers=_auth(token_view)
    )

    assert response.status_code == HTTPStatus.OK
    assert len(response.json()['data']) == 1


async def test_sem_permissao_retorna_403(client, indisp, token_sem_perm):
    response = await client.get(
        f'/indisp/{indisp.id}/logs', headers=_auth(token_sem_perm)
    )

    assert response.status_code == HTTPStatus.FORBIDDEN
    assert response.json()['message'] == ('Permissão negada: ops.indisp.view')


async def test_dono_le_sem_role(client, session, users, indisp):
    """`other_user` é o dono da indisp e tripulante da '11gt', sem role."""
    user, other_user = users
    await _add_log(session, user.id, indisp.id, 'create')

    response = await client.get(
        f'/indisp/{indisp.id}/logs',
        headers=_auth(_fatbird_token_sem_role(other_user)),
    )

    assert response.status_code == HTTPStatus.OK
    assert len(response.json()['data']) == 1


async def test_colega_sem_role_retorna_403(client, session, indisp):
    """Tripulante da mesma org, sem role e sem ser o dono: 403."""
    colega = UserFactory(unidade='11gt')
    colega.active = True
    session.add(colega)
    await session.flush()
    session.add(TripFactory(user_id=colega.id, uae='11gt', active=True))
    await session.commit()

    response = await client.get(
        f'/indisp/{indisp.id}/logs',
        headers=_auth(_fatbird_token_sem_role(colega)),
    )

    assert response.status_code == HTTPStatus.FORBIDDEN
    assert response.json()['message'] == ('Permissão negada: ops.indisp.view')


async def test_indisp_removida_continua_com_historico(
    client, session, users, indisp, token
):
    """`deleted_at` fora do filtro: o log de remoção segue legível."""
    user, _ = users
    await _add_log(session, user.id, indisp.id, 'create')

    delete = await client.delete(f'/indisp/{indisp.id}', headers=_auth(token))
    assert delete.status_code == HTTPStatus.OK

    response = await client.get(
        f'/indisp/{indisp.id}/logs', headers=_auth(token)
    )

    assert response.status_code == HTTPStatus.OK
    assert [log['action'] for log in response.json()['data']] == [
        'delete',
        'create',
    ]


async def test_indisp_de_outra_org_retorna_404(client, session, users, token):
    """Dono tripulante de outra org: 404 mesmo para admin da '11gt'."""
    user, _ = users
    de_outra_org = UserFactory(unidade='1gt')
    session.add(de_outra_org)
    await session.flush()
    session.add(TripFactory(user_id=de_outra_org.id, uae='1gt', active=True))
    indisp_outra = IndispFactory(user_id=de_outra_org.id, created_by=user.id)
    session.add(indisp_outra)
    await session.commit()
    await session.refresh(indisp_outra)
    await _add_log(session, user.id, indisp_outra.id, 'create')

    response = await client.get(
        f'/indisp/{indisp_outra.id}/logs', headers=_auth(token)
    )

    assert response.status_code == HTTPStatus.NOT_FOUND
    assert response.json()['message'] == 'Indisponibilidade não encontrada'


async def test_indisp_inexistente_retorna_404(client, token):
    response = await client.get('/indisp/999999/logs', headers=_auth(token))

    assert response.status_code == HTTPStatus.NOT_FOUND
    assert response.json()['message'] == 'Indisponibilidade não encontrada'
