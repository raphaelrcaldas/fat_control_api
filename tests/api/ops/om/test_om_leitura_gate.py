"""GET /ops/om e GET /ops/om/{id} exigem 'ops.ordem_missao.view'.

O Quadro Operacional lê a mesma listagem: sem a permissão de leitura de OM
ele também não carrega.
"""

from http import HTTPStatus

import pytest

from tests.factories import OrdemMissaoFactory

pytestmark = pytest.mark.anyio

NEGADO = 'Permissão negada: ops.ordem_missao.view'


def _auth(token):
    return {'Authorization': f'Bearer {token}'}


@pytest.fixture
async def om(session, users):
    user, _ = users
    ordem = OrdemMissaoFactory(created_by=user.id, uae='11gt')
    session.add(ordem)
    await session.commit()
    await session.refresh(ordem)
    return ordem


async def test_listar_sem_permissao_retorna_403(client, om, token_sem_perm):
    response = await client.get('/ops/om/', headers=_auth(token_sem_perm))

    assert response.status_code == HTTPStatus.FORBIDDEN
    assert response.json()['message'] == NEGADO


async def test_detalhe_sem_permissao_retorna_403(client, om, token_sem_perm):
    response = await client.get(
        f'/ops/om/{om.id}', headers=_auth(token_sem_perm)
    )

    assert response.status_code == HTTPStatus.FORBIDDEN
    assert response.json()['message'] == NEGADO


async def test_view_do_quadro_nao_libera_a_leitura_de_om(
    client, users, om, conceder, make_org_token
):
    user, _ = users
    await conceder(user, 'ops.quadro', 'view')
    token = await make_org_token(user)

    response = await client.get('/ops/om/', headers=_auth(token))

    assert response.status_code == HTTPStatus.FORBIDDEN


async def test_view_libera_listagem_e_detalhe(
    client, users, om, conceder, make_org_token
):
    """Libera por permissão, não só pelo bypass de admin."""
    user, _ = users
    await conceder(user, 'ops.ordem_missao', 'view')
    token = await make_org_token(user)

    lista = await client.get('/ops/om/', headers=_auth(token))
    detalhe = await client.get(f'/ops/om/{om.id}', headers=_auth(token))

    assert lista.status_code == HTTPStatus.OK
    assert [o['id'] for o in lista.json()['data']] == [om.id]
    assert detalhe.status_code == HTTPStatus.OK
    assert detalhe.json()['data']['id'] == om.id
