"""Listagem de cartões de instrução (`GET /instrucao/cartoes/`): pilotos
ativos da org ativa.

O gate de `view` (403) e o isolamento de órfãos/exclusão estão em
`test_instrucao_cartoes_scope.py`; aqui ficam o conteúdo, a ordem e o
escopo da listagem.
"""

from datetime import date
from http import HTTPStatus

import pytest

from fcontrol_api.models.instrucao.cartoes import Cartao
from tests.factories import TripFactory, UserFactory

pytestmark = pytest.mark.anyio

URL = '/instrucao/cartoes/'


def _auth(token):
    return {'Authorization': f'Bearer {token}'}


async def _mk_trip(
    session,
    *,
    p_g='3s',
    func='pil',
    uae='11gt',
    trip_ativo=True,
    user_ativo=True,
    ant_rel=100,
    cartao=None,
):
    # `ult_promo` fixo: a factory sorteia, e ela precede `ant_rel` na ordem.
    user = UserFactory(
        p_g=p_g, unidade=uae, ant_rel=ant_rel, ult_promo=date(2020, 1, 1)
    )
    user.active = user_ativo
    session.add(user)
    await session.flush()
    trip = TripFactory(
        user_id=user.id,
        uae=uae,
        func=func,
        active=trip_ativo,
        proj='kc-390' if uae == '11gt' else 'c-130',
    )
    session.add(trip)
    if cartao is not None:
        session.add(Cartao(user_id=user.id, **cartao))
    await session.commit()
    await session.refresh(user)
    await session.refresh(trip)
    return user, trip


def _user_ids(resp):
    return [i['user_id'] for i in resp.json()['data']]


CARTAO_COMPLETO = {
    'ptai_validade': date(2026, 1, 1),
    'tai_s_validade': date(2026, 2, 2),
    'tai_s1_validade': date(2026, 3, 3),
    'cvi_validade': date(2026, 4, 4),
    'hab_espanhol': 'B1',
    'val_espanhol': date(2026, 5, 5),
    'hab_ingles': 'C2',
    'val_ingles': date(2026, 6, 6),
}


async def test_list_cartoes_traz_dados_do_piloto_e_do_cartao(
    client, session, token
):
    user, trip = await _mk_trip(session, cartao=CARTAO_COMPLETO)

    response = await client.get(URL, headers=_auth(token))

    assert response.status_code == HTTPStatus.OK
    (item,) = response.json()['data']
    assert item['trip_id'] == trip.id
    assert item['user_id'] == user.id
    assert item['p_g'] == '3s'
    assert item['nome_guerra'] == user.nome_guerra
    assert item['saram'] == user.saram
    cartao = item['cartao']
    assert cartao['user_id'] == user.id
    assert cartao['ptai_validade'] == '2026-01-01'
    assert cartao['tai_s_validade'] == '2026-02-02'
    assert cartao['tai_s1_validade'] == '2026-03-03'
    assert cartao['cvi_validade'] == '2026-04-04'
    assert cartao['hab_espanhol'] == 'B1'
    assert cartao['val_espanhol'] == '2026-05-05'
    assert cartao['hab_ingles'] == 'C2'
    assert cartao['val_ingles'] == '2026-06-06'


async def test_list_cartoes_piloto_sem_cartao_vem_com_cartao_nulo(
    client, session, token
):
    user, _ = await _mk_trip(session)

    response = await client.get(URL, headers=_auth(token))

    assert response.status_code == HTTPStatus.OK
    (item,) = response.json()['data']
    assert item['user_id'] == user.id
    assert item['cartao'] is None


async def test_list_cartoes_so_pilotos(client, session, token):
    piloto, _ = await _mk_trip(session, func='pil')
    await _mk_trip(session, func='oe')
    await _mk_trip(session, func='mc')

    response = await client.get(URL, headers=_auth(token))

    assert response.status_code == HTTPStatus.OK
    assert _user_ids(response) == [piloto.id]


async def test_list_cartoes_so_ativos_da_org_ativa(client, session, token):
    ativo, _ = await _mk_trip(session)
    await _mk_trip(session, trip_ativo=False)
    await _mk_trip(session, user_ativo=False)
    await _mk_trip(session, uae='1gt')

    response = await client.get(URL, headers=_auth(token))

    assert response.status_code == HTTPStatus.OK
    assert _user_ids(response) == [ativo.id]


async def test_list_cartoes_ordena_por_posto_e_antiguidade(
    client, session, token
):
    cb, _ = await _mk_trip(session, p_g='cb')
    s3_moderno, _ = await _mk_trip(session, p_g='3s', ant_rel=50)
    s2, _ = await _mk_trip(session, p_g='2s')
    s3_antigo, _ = await _mk_trip(session, p_g='3s', ant_rel=5)

    response = await client.get(URL, headers=_auth(token))

    assert response.status_code == HTTPStatus.OK
    assert _user_ids(response) == [s2.id, s3_antigo.id, s3_moderno.id, cb.id]


async def test_list_cartoes_sem_token_401(client):
    response = await client.get(URL)

    assert response.status_code == HTTPStatus.UNAUTHORIZED


async def test_list_cartoes_sem_org_ativa_400(client, token_sistema):
    response = await client.get(URL, headers=_auth(token_sistema))

    assert response.status_code == HTTPStatus.BAD_REQUEST
