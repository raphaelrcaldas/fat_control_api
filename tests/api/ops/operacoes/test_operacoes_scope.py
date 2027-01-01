"""Isolamento cross-org de operações (/operacoes).

Toda operação carrega `uae`; os handlers filtram por `active_org` (via
`_get_op`). Um admin da '11gt' não apaga operação da '1gt'.
"""

from http import HTTPStatus

import pytest
from sqlalchemy import select

from fcontrol_api.models.shared.operacao import Operacao, OperacaoPessoal
from tests.factories import OperacaoFactory

pytestmark = pytest.mark.anyio

URL = '/ops/operacoes/'


def _auth(token):
    return {'Authorization': f'Bearer {token}'}


@pytest.fixture
async def op_1gt(session, users):
    _, other = users
    op = OperacaoFactory(created_by=other.id, uae='1gt')
    session.add(op)
    await session.commit()
    await session.refresh(op)
    return op


async def test_delete_cross_org_404(client, session, op_1gt, token):
    resp = await client.delete(f'{URL}{op_1gt.id}', headers=_auth(token))
    assert resp.status_code == HTTPStatus.NOT_FOUND

    # Operação da '1gt' segue no banco.
    still = await session.get(Operacao, op_1gt.id)
    assert still is not None


async def test_lista_nao_traz_op_de_outra_org(client, op_1gt, token):
    resp = await client.get(URL, headers=_auth(token))
    assert resp.status_code == HTTPStatus.OK
    ids = {op['id'] for op in resp.json()['data']['items']}
    assert op_1gt.id not in ids


@pytest.fixture
async def op_11gt(session, users):
    user, _ = users
    op = OperacaoFactory(created_by=user.id)
    session.add(op)
    await session.commit()
    return op


async def _transferir(session, militar):
    militar.unidade = '1gt'
    await session.commit()


def _periodo(user_id, func='Apoio'):
    return {
        'user_id': user_id,
        'func': func,
        'sit': 'd',
        'data_ingresso': '2025-06-02',
        'data_regresso': '2025-06-08',
    }


async def test_associar_militar_de_outra_unidade_400(
    client, session, users, op_11gt, token
):
    """Recusa, não grava e não devolve os dados dele."""
    _, outro = users
    await _transferir(session, outro)

    resp = await client.post(
        f'{URL}{op_11gt.id}/pessoal',
        json=_periodo(outro.id),
        headers=_auth(token),
    )

    assert resp.status_code == HTTPStatus.BAD_REQUEST
    assert outro.saram not in resp.text
    assert await session.scalar(select(OperacaoPessoal.id)) is None


async def test_trocar_por_militar_de_outra_unidade_400(
    client, session, users, op_11gt, token
):
    user, outro = users
    url = f'{URL}{op_11gt.id}/pessoal'
    novo = await client.post(url, json=_periodo(user.id), headers=_auth(token))
    await _transferir(session, outro)

    resp = await client.put(
        f'{url}/{novo.json()["data"]["id"]}',
        json=_periodo(outro.id),
        headers=_auth(token),
    )

    assert resp.status_code == HTTPStatus.BAD_REQUEST
    assert await session.scalar(select(OperacaoPessoal.user_id)) == user.id


async def test_transferido_que_ja_estava_continua_editavel(
    client, session, users, op_11gt, token
):
    _, outro = users
    url = f'{URL}{op_11gt.id}/pessoal'
    novo = await client.post(
        url, json=_periodo(outro.id), headers=_auth(token)
    )
    await _transferir(session, outro)

    resp = await client.put(
        f'{url}/{novo.json()["data"]["id"]}',
        json=_periodo(outro.id, func='Manutenção'),
        headers=_auth(token),
    )

    assert resp.status_code == HTTPStatus.OK
    assert await session.scalar(select(OperacaoPessoal.func)) == 'Manutenção'
