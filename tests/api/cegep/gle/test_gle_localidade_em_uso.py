"""Exclusao de localidade especial usada em missao salva."""

from http import HTTPStatus

import pytest

pytestmark = pytest.mark.anyio

URL = '/cegep/gle'


async def test_localidade_em_uso_nao_e_excluida(client, token, users, loc_a):
    user, _ = users
    auth = {'Authorization': f'Bearer {token}'}
    url = f'{URL}/{loc_a.id}'
    missao = await client.post(
        f'{URL}/missoes',
        headers=auth,
        json={
            'descricao': 'OS 168',
            'trechos': [
                {
                    'loc_esp_id': loc_a.id,
                    'chegada': '2026-04-26T14:15:00',
                    'afastamento': '2026-05-29T02:35:00',
                }
            ],
            'militares_ids': [user.id],
        },
    )
    assert missao.status_code == HTTPStatus.CREATED

    resp = await client.delete(url, headers=auth)

    assert resp.status_code == HTTPStatus.CONFLICT
    assert 'missão salva' in resp.json()['message']


async def test_localidade_sem_missao_e_excluida(client, token, loc_a):
    resp = await client.delete(
        f'{URL}/{loc_a.id}', headers={'Authorization': f'Bearer {token}'}
    )

    assert resp.status_code == HTTPStatus.OK
