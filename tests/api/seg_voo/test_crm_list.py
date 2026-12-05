"""Listagem de CRM (`GET /seg-voo/crm/`): tripulantes ativos da org ativa.

O gate de `view` (403) e o isolamento do CRM por usuário/órfão estão em
`test_crm_scope.py`; aqui ficam o conteúdo, a ordem, os filtros e o escopo
da listagem.
"""

from datetime import date
from http import HTTPStatus

import pytest

from fcontrol_api.models.seg_voo.crm import CrmCertificado
from tests.factories import TripFactory, UserFactory

pytestmark = pytest.mark.anyio

URL = '/seg-voo/crm/'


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
    crm=None,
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
    if crm is not None:
        session.add(
            CrmCertificado(
                user_id=user.id,
                data_realizacao=crm[0],
                data_validade=crm[1],
            )
        )
    await session.commit()
    await session.refresh(user)
    await session.refresh(trip)
    return user, trip


def _user_ids(resp):
    return [i['user_id'] for i in resp.json()['data']]


async def test_list_crm_traz_dados_do_tripulante_e_do_certificado(
    client, session, token
):
    user, trip = await _mk_trip(
        session, crm=(date(2025, 1, 10), date(2026, 1, 10))
    )

    response = await client.get(URL, headers=_auth(token))

    assert response.status_code == HTTPStatus.OK
    (item,) = response.json()['data']
    assert item['trip_id'] == trip.id
    assert item['user_id'] == user.id
    assert item['p_g'] == '3s'
    assert item['nome_guerra'] == user.nome_guerra
    assert item['saram'] == user.saram
    assert item['trig'] == trip.trig
    assert item['func'] == 'pil'
    assert item['crm']['user_id'] == user.id
    assert item['crm']['data_realizacao'] == '2025-01-10'
    assert item['crm']['data_validade'] == '2026-01-10'


async def test_list_crm_tripulante_sem_certificado_vem_com_crm_nulo(
    client, session, token
):
    user, _ = await _mk_trip(session)

    response = await client.get(URL, headers=_auth(token))

    assert response.status_code == HTTPStatus.OK
    (item,) = response.json()['data']
    assert item['user_id'] == user.id
    assert item['crm'] is None


async def test_list_crm_so_ativos_da_org_ativa(client, session, token):
    ativo, _ = await _mk_trip(session)
    await _mk_trip(session, trip_ativo=False)
    await _mk_trip(session, user_ativo=False)
    await _mk_trip(session, uae='1gt')

    response = await client.get(URL, headers=_auth(token))

    assert response.status_code == HTTPStatus.OK
    assert _user_ids(response) == [ativo.id]


async def test_list_crm_ordena_por_posto_e_antiguidade(client, session, token):
    cb, _ = await _mk_trip(session, p_g='cb')
    s3_moderno, _ = await _mk_trip(session, p_g='3s', ant_rel=50)
    s2, _ = await _mk_trip(session, p_g='2s')
    s3_antigo, _ = await _mk_trip(session, p_g='3s', ant_rel=5)

    response = await client.get(URL, headers=_auth(token))

    assert response.status_code == HTTPStatus.OK
    assert _user_ids(response) == [s2.id, s3_antigo.id, s3_moderno.id, cb.id]


async def test_list_crm_filtra_por_posto(client, session, token):
    s2, _ = await _mk_trip(session, p_g='2s')
    s3, _ = await _mk_trip(session, p_g='3s')
    await _mk_trip(session, p_g='cb')

    um = await client.get(URL, params={'p_g': '3s'}, headers=_auth(token))
    dois = await client.get(
        URL, params={'p_g': '2s, 3s'}, headers=_auth(token)
    )

    assert _user_ids(um) == [s3.id]
    assert _user_ids(dois) == [s2.id, s3.id]


async def test_list_crm_filtra_por_funcao(client, session, token):
    piloto, _ = await _mk_trip(session, func='pil')
    oe, _ = await _mk_trip(session, func='oe')
    await _mk_trip(session, func='mc')

    um = await client.get(URL, params={'funcao': 'oe'}, headers=_auth(token))
    dois = await client.get(
        URL, params={'funcao': 'pil,oe'}, headers=_auth(token)
    )

    assert _user_ids(um) == [oe.id]
    assert sorted(_user_ids(dois)) == sorted([piloto.id, oe.id])


async def test_list_crm_filtros_combinados(client, session, token):
    alvo, _ = await _mk_trip(session, p_g='3s', func='oe')
    await _mk_trip(session, p_g='3s', func='pil')
    await _mk_trip(session, p_g='2s', func='oe')

    response = await client.get(
        URL, params={'p_g': '3s', 'funcao': 'oe'}, headers=_auth(token)
    )

    assert _user_ids(response) == [alvo.id]


async def test_list_crm_filtro_sem_resultado_devolve_lista_vazia(
    client, session, token
):
    await _mk_trip(session, p_g='3s')

    response = await client.get(
        URL, params={'p_g': '2s'}, headers=_auth(token)
    )

    assert response.status_code == HTTPStatus.OK
    assert response.json()['data'] == []


async def test_list_crm_sem_token_401(client):
    response = await client.get(URL)

    assert response.status_code == HTTPStatus.UNAUTHORIZED


async def test_list_crm_sem_org_ativa_400(client, token_sistema):
    response = await client.get(URL, headers=_auth(token_sistema))

    assert response.status_code == HTTPStatus.BAD_REQUEST
