"""Escritas de CRM (`/seg-voo/crm`): upsert, exclusão e limpeza de órfãos.

CRM pendura num tripulante (escopo `Tripulante.uae`): o alvo é resolvido na
org ativa antes de qualquer escrita. O `PUT` decide a ação do RBAC em
runtime (`update` se o certificado existe, senão `create`), então o gate é
exercitado com um vínculo não-admin que recebe só uma das ações. A listagem
e o isolamento de leitura estão em `test_crm_list.py` e `test_crm_scope.py`.
"""

from datetime import date
from http import HTTPStatus

import pytest
from sqlalchemy import select

from fcontrol_api.models.seg_voo.crm import CrmCertificado
from fcontrol_api.models.shared.tripulantes import Tripulante
from tests.factories import TripFactory, UserFactory

pytestmark = pytest.mark.anyio

URL = '/seg-voo/crm/'
ORFAOS_URL = '/seg-voo/crm/orfaos'
RESOURCE = 'seg_voo.crm'

REALIZACAO = date(2025, 1, 10)
VALIDADE = date(2026, 1, 10)
PAYLOAD = {'data_realizacao': '2025-03-01', 'data_validade': '2026-03-01'}


def _auth(token):
    return {'Authorization': f'Bearer {token}'}


async def _mk_trip(
    session, *, uae='11gt', trip_ativo=True, user_ativo=True, crm=False
):
    user = UserFactory(unidade=uae)
    user.active = user_ativo
    session.add(user)
    await session.flush()
    trip = TripFactory(user_id=user.id, uae=uae, active=trip_ativo)
    session.add(trip)
    if crm:
        session.add(
            CrmCertificado(
                user_id=user.id,
                data_realizacao=REALIZACAO,
                data_validade=VALIDADE,
            )
        )
    await session.commit()
    return user, trip


async def _crm_de(session, user_id):
    """Relê o CRM do banco (`populate_existing` ignora o identity map)."""
    return await session.scalar(
        select(CrmCertificado)
        .where(CrmCertificado.user_id == user_id)
        .execution_options(populate_existing=True)
    )


# ── GET /user/{user_id} ────────────────────────────────────────────


async def test_get_by_user_admin_le_crm_de_tripulante_da_org(
    client, session, token
):
    user, _ = await _mk_trip(session, crm=True)

    resp = await client.get(f'{URL}user/{user.id}', headers=_auth(token))

    assert resp.status_code == HTTPStatus.OK
    data = resp.json()['data']
    assert data['user_id'] == user.id
    assert data['data_realizacao'] == '2025-01-10'
    assert data['data_validade'] == '2026-01-10'


async def test_get_by_user_sem_certificado_devolve_none(
    client, session, token
):
    user, _ = await _mk_trip(session)

    resp = await client.get(f'{URL}user/{user.id}', headers=_auth(token))

    assert resp.status_code == HTTPStatus.OK
    assert resp.json()['data'] is None


async def test_get_by_user_sem_token_401(client):
    resp = await client.get(f'{URL}user/1')

    assert resp.status_code == HTTPStatus.UNAUTHORIZED


# ── PUT /{trip_id} (upsert) ────────────────────────────────────────


async def test_upsert_cria_certificado(client, session, token):
    user, trip = await _mk_trip(session)
    assert await _crm_de(session, user.id) is None

    resp = await client.put(
        f'{URL}{trip.id}', json=PAYLOAD, headers=_auth(token)
    )

    assert resp.status_code == HTTPStatus.OK
    assert resp.json()['message'] == 'Certificado CRM cadastrado com sucesso'
    crm = await _crm_de(session, user.id)
    assert crm is not None
    assert crm.data_realizacao == date(2025, 3, 1)
    assert crm.data_validade == date(2026, 3, 1)


async def test_upsert_atualiza_certificado_existente(client, session, token):
    user, trip = await _mk_trip(session, crm=True)
    id_antes = (await _crm_de(session, user.id)).id

    resp = await client.put(
        f'{URL}{trip.id}', json=PAYLOAD, headers=_auth(token)
    )

    assert resp.status_code == HTTPStatus.OK
    assert resp.json()['message'] == 'Certificado CRM atualizado com sucesso'
    crm = await _crm_de(session, user.id)
    assert crm.id == id_antes  # atualizou a linha, não criou outra
    assert crm.data_realizacao == date(2025, 3, 1)
    assert crm.data_validade == date(2026, 3, 1)


async def test_upsert_parcial_preserva_o_que_nao_foi_enviado(
    client, session, token
):
    user, trip = await _mk_trip(session, crm=True)

    resp = await client.put(
        f'{URL}{trip.id}',
        json={'data_validade': '2027-06-01'},
        headers=_auth(token),
    )

    assert resp.status_code == HTTPStatus.OK
    crm = await _crm_de(session, user.id)
    assert crm.data_realizacao == REALIZACAO
    assert crm.data_validade == date(2027, 6, 1)


async def test_upsert_null_explicito_limpa_o_campo(client, session, token):
    user, trip = await _mk_trip(session, crm=True)

    resp = await client.put(
        f'{URL}{trip.id}',
        json={'data_validade': None},
        headers=_auth(token),
    )

    assert resp.status_code == HTTPStatus.OK
    crm = await _crm_de(session, user.id)
    assert crm.data_validade is None
    assert crm.data_realizacao == REALIZACAO


async def test_upsert_nao_toca_certificado_de_outro_tripulante(
    client, session, token
):
    _, trip = await _mk_trip(session)
    vizinho, _ = await _mk_trip(session, crm=True)

    resp = await client.put(
        f'{URL}{trip.id}', json=PAYLOAD, headers=_auth(token)
    )

    assert resp.status_code == HTTPStatus.OK
    crm = await _crm_de(session, vizinho.id)
    assert crm.data_realizacao == REALIZACAO
    assert crm.data_validade == VALIDADE


async def test_upsert_tripulante_inexistente_404(client, token):
    resp = await client.put(URL + '999999', json=PAYLOAD, headers=_auth(token))

    assert resp.status_code == HTTPStatus.NOT_FOUND
    # Escopo do tripulante, não rota inexistente ('Not Found').
    assert resp.json()['message'] == 'Tripulante não encontrado'


async def test_upsert_tripulante_inativo_404(client, session, token):
    user, trip = await _mk_trip(session, trip_ativo=False)

    resp = await client.put(
        f'{URL}{trip.id}', json=PAYLOAD, headers=_auth(token)
    )

    assert resp.status_code == HTTPStatus.NOT_FOUND
    assert resp.json()['message'] == 'Tripulante não encontrado'
    assert await _crm_de(session, user.id) is None


async def test_upsert_cross_org_404_e_nao_grava(client, session, token):
    user, trip = await _mk_trip(session, uae='1gt')

    resp = await client.put(
        f'{URL}{trip.id}', json=PAYLOAD, headers=_auth(token)
    )

    assert resp.status_code == HTTPStatus.NOT_FOUND
    assert resp.json()['message'] == 'Tripulante não encontrado'
    assert await _crm_de(session, user.id) is None


async def test_upsert_cross_org_nao_altera_certificado_existente(
    client, session, token
):
    user, trip = await _mk_trip(session, uae='1gt', crm=True)

    resp = await client.put(
        f'{URL}{trip.id}', json=PAYLOAD, headers=_auth(token)
    )

    assert resp.status_code == HTTPStatus.NOT_FOUND
    crm = await _crm_de(session, user.id)
    assert crm.data_realizacao == REALIZACAO
    assert crm.data_validade == VALIDADE


async def test_upsert_validade_anterior_a_realizacao_422(
    client, session, token
):
    user, trip = await _mk_trip(session, crm=True)

    resp = await client.put(
        f'{URL}{trip.id}',
        json={'data_realizacao': '2025-06-01', 'data_validade': '2025-01-01'},
        headers=_auth(token),
    )

    assert resp.status_code == HTTPStatus.UNPROCESSABLE_ENTITY
    crm = await _crm_de(session, user.id)
    assert crm.data_realizacao == REALIZACAO
    assert crm.data_validade == VALIDADE


@pytest.mark.parametrize(
    'corpo',
    [
        {'data_realizacao': 'ontem'},
        {'data_validade': '2026-13-45'},
        {'data_realizacao': 123.5},
    ],
)
async def test_upsert_data_invalida_422(client, session, token, corpo):
    user, trip = await _mk_trip(session)

    resp = await client.put(
        f'{URL}{trip.id}', json=corpo, headers=_auth(token)
    )

    assert resp.status_code == HTTPStatus.UNPROCESSABLE_ENTITY
    assert await _crm_de(session, user.id) is None


async def test_upsert_trip_id_nao_numerico_422(client, token):
    resp = await client.put(URL + 'abc', json=PAYLOAD, headers=_auth(token))

    assert resp.status_code == HTTPStatus.UNPROCESSABLE_ENTITY


async def test_upsert_sem_token_401(client, session):
    _, trip = await _mk_trip(session)

    resp = await client.put(f'{URL}{trip.id}', json=PAYLOAD)

    assert resp.status_code == HTTPStatus.UNAUTHORIZED


async def test_upsert_sem_org_ativa_400(client, session, token_sistema):
    user, trip = await _mk_trip(session)

    resp = await client.put(
        f'{URL}{trip.id}', json=PAYLOAD, headers=_auth(token_sistema)
    )

    assert resp.status_code == HTTPStatus.BAD_REQUEST
    assert await _crm_de(session, user.id) is None


async def test_upsert_so_com_update_nao_cria_403(
    client, session, ator, conceder, token_ator
):
    """Granularidade: cadastrar novo exige 'create', não basta 'update'."""
    await conceder(ator, RESOURCE, 'update')
    user, trip = await _mk_trip(session)

    resp = await client.put(
        f'{URL}{trip.id}', json=PAYLOAD, headers=_auth(await token_ator())
    )

    assert resp.status_code == HTTPStatus.FORBIDDEN
    assert await _crm_de(session, user.id) is None


async def test_upsert_so_com_create_nao_atualiza_403(
    client, session, ator, conceder, token_ator
):
    """Granularidade: editar existente exige 'update', não basta 'create'."""
    await conceder(ator, RESOURCE, 'create')
    user, trip = await _mk_trip(session, crm=True)

    resp = await client.put(
        f'{URL}{trip.id}', json=PAYLOAD, headers=_auth(await token_ator())
    )

    assert resp.status_code == HTTPStatus.FORBIDDEN
    crm = await _crm_de(session, user.id)
    assert crm.data_realizacao == REALIZACAO
    assert crm.data_validade == VALIDADE


async def test_upsert_com_create_cadastra(
    client, session, ator, conceder, token_ator
):
    await conceder(ator, RESOURCE, 'create')
    user, trip = await _mk_trip(session)

    resp = await client.put(
        f'{URL}{trip.id}', json=PAYLOAD, headers=_auth(await token_ator())
    )

    assert resp.status_code == HTTPStatus.OK
    assert await _crm_de(session, user.id) is not None


async def test_upsert_com_update_atualiza(
    client, session, ator, conceder, token_ator
):
    await conceder(ator, RESOURCE, 'update')
    user, trip = await _mk_trip(session, crm=True)

    resp = await client.put(
        f'{URL}{trip.id}', json=PAYLOAD, headers=_auth(await token_ator())
    )

    assert resp.status_code == HTTPStatus.OK
    crm = await _crm_de(session, user.id)
    assert crm.data_validade == date(2026, 3, 1)


async def test_upsert_sem_permissao_nao_vaza_existencia_do_alvo(
    client, session, token_sem_perm
):
    """O 404 do alvo vem antes do 403: tripulante de outra org segue 404."""
    _, trip = await _mk_trip(session, uae='1gt')

    resp = await client.put(
        f'{URL}{trip.id}', json=PAYLOAD, headers=_auth(token_sem_perm)
    )

    assert resp.status_code == HTTPStatus.NOT_FOUND


# ── DELETE /{trip_id} ──────────────────────────────────────────────


async def test_delete_remove_certificado(client, session, token):
    user, trip = await _mk_trip(session, crm=True)

    resp = await client.delete(f'{URL}{trip.id}', headers=_auth(token))

    assert resp.status_code == HTTPStatus.OK
    assert resp.json()['message'] == 'Certificado CRM removido com sucesso'
    assert await _crm_de(session, user.id) is None


async def test_delete_preserva_certificado_de_outros(client, session, token):
    _, trip = await _mk_trip(session, crm=True)
    vizinho, _ = await _mk_trip(session, crm=True)
    outra_org, _ = await _mk_trip(session, uae='1gt', crm=True)

    resp = await client.delete(f'{URL}{trip.id}', headers=_auth(token))

    assert resp.status_code == HTTPStatus.OK
    assert await _crm_de(session, vizinho.id) is not None
    assert await _crm_de(session, outra_org.id) is not None


async def test_delete_preserva_o_tripulante(client, session, token):
    user, trip = await _mk_trip(session, crm=True)

    resp = await client.delete(f'{URL}{trip.id}', headers=_auth(token))

    assert resp.status_code == HTTPStatus.OK
    assert await _crm_de(session, user.id) is None
    persistido = await session.get(Tripulante, trip.id, populate_existing=True)
    assert persistido is not None
    assert persistido.active is True


async def test_delete_tripulante_inexistente_404(client, token):
    resp = await client.delete(URL + '999999', headers=_auth(token))

    assert resp.status_code == HTTPStatus.NOT_FOUND
    assert resp.json()['message'] == 'Tripulante não encontrado'


async def test_delete_tripulante_inativo_404_e_preserva(
    client, session, token
):
    user, trip = await _mk_trip(session, trip_ativo=False, crm=True)

    resp = await client.delete(f'{URL}{trip.id}', headers=_auth(token))

    assert resp.status_code == HTTPStatus.NOT_FOUND
    assert resp.json()['message'] == 'Tripulante não encontrado'
    assert await _crm_de(session, user.id) is not None


async def test_delete_sem_certificado_404(client, session, token):
    _, trip = await _mk_trip(session)

    resp = await client.delete(f'{URL}{trip.id}', headers=_auth(token))

    assert resp.status_code == HTTPStatus.NOT_FOUND
    assert resp.json()['message'] == 'Certificado CRM não encontrado'


async def test_delete_sem_permissao_403_e_preserva(
    client, session, token_sem_perm
):
    user, trip = await _mk_trip(session, crm=True)

    resp = await client.delete(
        f'{URL}{trip.id}', headers=_auth(token_sem_perm)
    )

    assert resp.status_code == HTTPStatus.FORBIDDEN
    assert await _crm_de(session, user.id) is not None


async def test_delete_com_permissao_delete(
    client, session, ator, conceder, token_ator
):
    await conceder(ator, RESOURCE, 'delete')
    user, trip = await _mk_trip(session, crm=True)

    resp = await client.delete(
        f'{URL}{trip.id}', headers=_auth(await token_ator())
    )

    assert resp.status_code == HTTPStatus.OK
    assert await _crm_de(session, user.id) is None


async def test_delete_sem_token_401(client, session):
    _, trip = await _mk_trip(session, crm=True)

    resp = await client.delete(f'{URL}{trip.id}')

    assert resp.status_code == HTTPStatus.UNAUTHORIZED


async def test_delete_sem_org_ativa_400(client, session, token_sistema):
    user, trip = await _mk_trip(session, crm=True)

    resp = await client.delete(f'{URL}{trip.id}', headers=_auth(token_sistema))

    assert resp.status_code == HTTPStatus.BAD_REQUEST
    assert await _crm_de(session, user.id) is not None


# ── GET /orfaos ────────────────────────────────────────────────────


async def test_orfaos_lista_so_inativos_com_certificado(
    client, session, token
):
    orfao, _ = await _mk_trip(session, user_ativo=False, crm=True)
    await _mk_trip(session, user_ativo=False)  # inativo sem CRM
    await _mk_trip(session, crm=True)  # ativo com CRM

    resp = await client.get(ORFAOS_URL, headers=_auth(token))

    assert resp.status_code == HTTPStatus.OK
    data = resp.json()['data']
    assert data['total_registros'] == 1
    (item,) = data['itens']
    assert item['user_id'] == orfao.id
    assert item['nome_guerra'] == orfao.nome_guerra
    assert item['p_g'] == orfao.p_g


async def test_orfaos_sem_token_401(client):
    resp = await client.get(ORFAOS_URL)

    assert resp.status_code == HTTPStatus.UNAUTHORIZED


async def test_orfaos_sem_org_ativa_400(client, token_sistema):
    resp = await client.get(ORFAOS_URL, headers=_auth(token_sistema))

    assert resp.status_code == HTTPStatus.BAD_REQUEST


# ── DELETE /orfaos ─────────────────────────────────────────────────


async def _delete_orfaos(client, token, user_ids):
    return await client.request(
        'DELETE',
        ORFAOS_URL,
        json={'user_ids': user_ids},
        headers=_auth(token),
    )


async def test_delete_orfaos_remove_so_os_selecionados(client, session, token):
    alvo, _ = await _mk_trip(session, user_ativo=False, crm=True)
    nao_selecionado, _ = await _mk_trip(session, user_ativo=False, crm=True)

    resp = await _delete_orfaos(client, token, [alvo.id])

    assert resp.status_code == HTTPStatus.OK
    assert resp.json()['data']['deleted'] == 1
    assert resp.json()['message'] == '1 certificado(s) CRM removido(s)'
    assert await _crm_de(session, alvo.id) is None
    assert await _crm_de(session, nao_selecionado.id) is not None


async def test_delete_orfaos_remove_varios(client, session, token):
    a, _ = await _mk_trip(session, user_ativo=False, crm=True)
    b, _ = await _mk_trip(session, user_ativo=False, crm=True)

    resp = await _delete_orfaos(client, token, [a.id, b.id])

    assert resp.json()['data']['deleted'] == 2
    assert await _crm_de(session, a.id) is None
    assert await _crm_de(session, b.id) is None


async def test_delete_orfaos_nao_remove_de_militar_ativo(
    client, session, token
):
    ativo, _ = await _mk_trip(session, crm=True)

    resp = await _delete_orfaos(client, token, [ativo.id])

    assert resp.status_code == HTTPStatus.OK
    assert resp.json()['data']['deleted'] == 0
    assert await _crm_de(session, ativo.id) is not None


async def test_delete_orfaos_ignora_id_inexistente(client, session, token):
    alvo, _ = await _mk_trip(session, user_ativo=False, crm=True)

    resp = await _delete_orfaos(client, token, [alvo.id, 999999])

    assert resp.status_code == HTTPStatus.OK
    assert resp.json()['data']['deleted'] == 1


@pytest.mark.parametrize(
    'corpo',
    [{'user_ids': []}, {}, {'user_ids': ['x']}, {'user_ids': 7}],
)
async def test_delete_orfaos_payload_invalido_422(client, token, corpo):
    resp = await client.request(
        'DELETE', ORFAOS_URL, json=corpo, headers=_auth(token)
    )

    assert resp.status_code == HTTPStatus.UNPROCESSABLE_ENTITY


async def test_delete_orfaos_sem_token_401(client):
    resp = await client.request('DELETE', ORFAOS_URL, json={'user_ids': [1]})

    assert resp.status_code == HTTPStatus.UNAUTHORIZED


async def test_delete_orfaos_sem_org_ativa_400(client, token_sistema):
    resp = await _delete_orfaos(client, token_sistema, [1])

    assert resp.status_code == HTTPStatus.BAD_REQUEST


async def test_delete_orfaos_com_permissao_delete(
    client, session, ator, conceder, token_ator
):
    await conceder(ator, RESOURCE, 'delete')
    alvo, _ = await _mk_trip(session, user_ativo=False, crm=True)

    resp = await _delete_orfaos(client, await token_ator(), [alvo.id])

    assert resp.status_code == HTTPStatus.OK
    assert await _crm_de(session, alvo.id) is None
