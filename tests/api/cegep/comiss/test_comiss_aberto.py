"""GET /cegep/comiss/aberto: aviso do cadastro, sem vazar outra org."""

from datetime import date
from http import HTTPStatus

import pytest

from tests.factories import ComissFactory

pytestmark = pytest.mark.anyio

URL = '/cegep/comiss/aberto'


async def _consultar(client, token, user_id):
    return await client.get(
        URL,
        params={'user_id': user_id},
        headers={'Authorization': f'Bearer {token}'},
    )


async def _criar(session, user_id, **campos):
    comiss = ComissFactory(user_id=user_id, **campos)
    session.add(comiss)
    await session.commit()
    await session.refresh(comiss)
    return comiss


async def test_militar_livre(client, users, token):
    resp = await _consultar(client, token, users[1].id)

    assert resp.status_code == HTTPStatus.OK
    assert resp.json()['data'] is None


async def test_so_fechado_e_livre(client, session, users, token):
    await _criar(session, users[1].id, status='fechado')

    resp = await _consultar(client, token, users[1].id)

    assert resp.status_code == HTTPStatus.OK
    assert resp.json()['data'] is None


async def test_aberto_na_org_ativa(client, session, users, token):
    comiss = await _criar(
        session, users[1].id, uae='11gt', data_ab=date(2026, 9, 13)
    )

    resp = await _consultar(client, token, users[1].id)

    assert resp.status_code == HTTPStatus.OK
    assert resp.json()['data'] == {'id': comiss.id, 'data_ab': '2026-09-13'}


async def test_aberto_em_outra_org_nao_vaza(client, session, users, token):
    await _criar(session, users[1].id, uae='1gt', data_ab=date(2026, 9, 13))

    resp = await _consultar(client, token, users[1].id)

    assert resp.status_code == HTTPStatus.OK
    assert resp.json()['data'] == {'id': None, 'data_ab': None}
    assert '1gt' not in resp.text
    assert '2026-09-13' not in resp.text


@pytest.mark.parametrize('ordem', [('11gt', '1gt'), ('1gt', '11gt')])
async def test_org_ativa_tem_preferencia(client, session, users, token, ordem):
    """Dado legado: mais de um aberto para o mesmo militar."""
    criados = {
        uae: await _criar(session, users[1].id, uae=uae) for uae in ordem
    }

    resp = await _consultar(client, token, users[1].id)

    assert resp.json()['data']['id'] == criados['11gt'].id


async def test_sem_permissao_403(client, users, token_sem_perm):
    resp = await _consultar(client, token_sem_perm, users[1].id)

    assert resp.status_code == HTTPStatus.FORBIDDEN


async def test_so_view_nao_basta(client, users, conceder, make_org_token):
    _, other = users
    await conceder(other, 'cegep.comiss', 'view')
    token = await make_org_token(other, active_org='11gt')

    resp = await _consultar(client, token, other.id)

    assert resp.status_code == HTTPStatus.FORBIDDEN


async def test_create_basta(client, users, conceder, make_org_token):
    _, other = users
    await conceder(other, 'cegep.comiss', 'create')
    token = await make_org_token(other, active_org='11gt')

    resp = await _consultar(client, token, other.id)

    assert resp.status_code == HTTPStatus.OK


async def test_sem_token_401(client):
    resp = await client.get(URL, params={'user_id': 1})

    assert resp.status_code == HTTPStatus.UNAUTHORIZED
