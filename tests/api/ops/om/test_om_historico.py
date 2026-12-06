"""Testes para GET /ops/om/{id}/logs (histórico de auditoria da OM).

Gate: 'ops.ordem_missao.view'. O gate autoriza a AÇÃO, não o ALVO: a OM é
escopada à org ativa e a removida (`deleted_at`) responde 404, igual ao
`get_ordem`. Fora do escopo é 404, nunca lista vazia.

(A fixture autouse `seed_aeronaves` do conftest do módulo cobre a FK de
`matricula_anv`.)
"""

import json
from datetime import datetime, timezone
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
from tests.factories import OrdemMissaoFactory

pytestmark = pytest.mark.anyio

RESOURCE = 'ops.ordem_missao'


def _auth(token):
    return {'Authorization': f'Bearer {token}'}


async def _add_log(session, user_id, resource_id, action, resource=RESOURCE):
    """Grava um log e commita (cada commit tem o seu `timestamp`)."""
    session.add(
        UserActionLog(
            user_id=user_id,
            action=action,
            resource=resource,
            resource_id=resource_id,
            before=json.dumps({'status': 'rascunho'}),
            after=json.dumps({'status': 'aprovada'}),
        )
    )
    await session.commit()


@pytest.fixture
async def om(session, users):
    user, _ = users
    ordem = OrdemMissaoFactory(created_by=user.id, uae='11gt')
    session.add(ordem)
    await session.commit()
    await session.refresh(ordem)
    return ordem


@pytest.fixture
async def token_view(users, session, make_org_token):
    """Token NÃO admin com `ops.ordem_missao.view` na '11gt'.

    Prova que o gate libera por permissão, e não só pelo bypass de admin.
    """
    user, _ = users

    res = Resources(name=RESOURCE, description='OM')
    session.add(res)
    await session.flush()

    perm = Permissions(resource_id=res.id, name='view', description='ver')
    session.add(perm)
    await session.flush()

    role = Roles(name='leitor_om', description='Lê ordens de missão')
    session.add(role)
    await session.flush()

    session.add(RolePermissions(role_id=role.id, permission_id=perm.id))
    session.add(
        UserRole(user_id=user.id, role_id=role.id, organizacao_id='11gt')
    )
    await session.commit()

    return await make_org_token(user)


async def test_admin_le_historico_em_ordem_desc(
    client, session, users, om, token
):
    user, _ = users
    await _add_log(session, user.id, om.id, 'create')
    await _add_log(session, user.id, om.id, 'patch')
    await _add_log(session, user.id, om.id, 'delete')

    response = await client.get(f'/ops/om/{om.id}/logs', headers=_auth(token))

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
    assert primeiro['resource_id'] == om.id
    # `before`/`after` seguem como string JSON.
    assert isinstance(primeiro['before'], str)
    assert json.loads(primeiro['after']) == {'status': 'aprovada'}


async def test_so_traz_logs_da_propria_om(client, session, users, om, token):
    """Log de outra OM e de outro recurso (mesmo id) não entra."""
    user, _ = users
    outra = OrdemMissaoFactory(created_by=user.id, uae='11gt')
    session.add(outra)
    await session.commit()
    await session.refresh(outra)

    await _add_log(session, user.id, om.id, 'create')
    await _add_log(session, user.id, outra.id, 'patch')
    await _add_log(session, user.id, om.id, 'update', resource='om_etiqueta')

    response = await client.get(f'/ops/om/{om.id}/logs', headers=_auth(token))

    assert response.status_code == HTTPStatus.OK
    assert [log['action'] for log in response.json()['data']] == ['create']


async def test_quem_tem_view_sem_ser_admin_le(
    client, session, users, om, token_view
):
    user, _ = users
    await _add_log(session, user.id, om.id, 'create')

    response = await client.get(
        f'/ops/om/{om.id}/logs', headers=_auth(token_view)
    )

    assert response.status_code == HTTPStatus.OK
    assert len(response.json()['data']) == 1


async def test_sem_permissao_retorna_403(client, om, token_sem_perm):
    response = await client.get(
        f'/ops/om/{om.id}/logs', headers=_auth(token_sem_perm)
    )

    assert response.status_code == HTTPStatus.FORBIDDEN
    assert response.json()['message'] == (
        'Permissão negada: ops.ordem_missao.view'
    )


async def test_om_de_outra_org_retorna_404(client, session, users, token):
    user, _ = users
    om_1gt = OrdemMissaoFactory(created_by=user.id, uae='1gt')
    session.add(om_1gt)
    await session.commit()
    await session.refresh(om_1gt)
    await _add_log(session, user.id, om_1gt.id, 'create')

    response = await client.get(
        f'/ops/om/{om_1gt.id}/logs', headers=_auth(token)
    )

    assert response.status_code == HTTPStatus.NOT_FOUND
    assert response.json()['message'] == 'Ordem de missão não encontrada'


async def test_om_removida_retorna_404(client, session, users, om, token):
    """Igual ao `get_ordem`: OM com `deleted_at` não existe para a leitura."""
    user, _ = users
    await _add_log(session, user.id, om.id, 'create')
    om.deleted_at = datetime.now(timezone.utc)
    await session.commit()

    response = await client.get(f'/ops/om/{om.id}/logs', headers=_auth(token))

    assert response.status_code == HTTPStatus.NOT_FOUND
    assert response.json()['message'] == 'Ordem de missão não encontrada'


async def test_om_inexistente_retorna_404(client, token):
    response = await client.get('/ops/om/999999/logs', headers=_auth(token))

    assert response.status_code == HTTPStatus.NOT_FOUND
    assert response.json()['message'] == 'Ordem de missão não encontrada'
