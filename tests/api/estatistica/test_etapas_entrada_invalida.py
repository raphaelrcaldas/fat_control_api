"""Entrada que o banco não aceita responde 422, não 500."""

from http import HTTPStatus

import pytest

pytestmark = pytest.mark.anyio

ETAPA = {
    'data': '2026-09-07',
    'origem': 'SBGL',
    'destino': 'SBBR',
    'dep': '10:00',
    'arr': '11:00',
    'tvoo': 60,
    'anv': '2853',
    'pousos': 1,
    'sagem': False,
    'parte1': False,
    'obs': None,
}
TRIP = {'trip_id': 1, 'func': 'pil', 'func_bordo': '1P'}
OI = {'esf_aer_id': 1, 'tipo_missao_id': 1, 'reg': 'd', 'tvoo': 60}


@pytest.mark.parametrize(
    'campos',
    [
        {'tripulantes': [{**TRIP, 'trip_id': 2**31}]},
        {'tripulantes': [{**TRIP, 'trip_id': -(2**31) - 1}]},
        {'oi_etapas': [{**OI, 'esf_aer_id': 32_768}]},
        {'oi_etapas': [{**OI, 'tipo_missao_id': 32_768}]},
        {'tow': 2**31},
        {'anv': '28\x00'},
    ],
)
async def test_fora_da_coluna_no_cadastro(client, token, campos):
    resposta = await client.post(
        '/estatistica/missao/with-etapas',
        headers={'Authorization': f'Bearer {token}'},
        json={'titulo': '1', 'etapas': [{**ETAPA, **campos}]},
    )

    assert resposta.status_code == HTTPStatus.UNPROCESSABLE_ENTITY


async def test_anv_com_caractere_nulo_na_edicao(client, token):
    resposta = await client.put(
        '/estatistica/etapas/1',
        headers={'Authorization': f'Bearer {token}'},
        json={'anv': '28\x00'},
    )

    assert resposta.status_code == HTTPStatus.UNPROCESSABLE_ENTITY
