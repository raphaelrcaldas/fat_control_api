"""Escritas de cartões de instrução (`/instrucao/cartoes`).

Cobre upsert, exclusão e limpeza de órfãos. O cartão pendura num tripulante
(escopo `Tripulante.uae`): o alvo é resolvido na org ativa antes de qualquer
escrita. O `PUT` decide a ação do RBAC em runtime (`update` se o cartão
existe, senão `create`), então o gate é exercitado com um vínculo não-admin
que recebe só uma das ações. A listagem está em `test_cartoes_list.py` e o
isolamento básico em `test_instrucao_cartoes_scope.py`.
"""

from datetime import date
from http import HTTPStatus

import pytest
from sqlalchemy import select

from fcontrol_api.models.instrucao.cartoes import Cartao
from fcontrol_api.models.shared.tripulantes import Tripulante
from tests.factories import TripFactory, UserFactory

pytestmark = pytest.mark.anyio

URL = '/instrucao/cartoes/'
ORFAOS_URL = '/instrucao/cartoes/orfaos'
RESOURCE = 'instrucao.cartoes'

CARTAO_BASE = {
    'ptai_validade': date(2026, 1, 1),
    'tai_s_validade': date(2026, 2, 2),
    'tai_s1_validade': date(2026, 3, 3),
    'cvi_validade': date(2026, 4, 4),
    'hab_espanhol': 'B1',
    'val_espanhol': date(2026, 5, 5),
    'hab_ingles': 'C2',
    'val_ingles': date(2026, 6, 6),
}
PAYLOAD = {
    'ptai_validade': '2027-01-01',
    'cvi_validade': '2027-04-04',
    'hab_ingles': 'B2',
    'val_ingles': '2027-06-06',
}


def _auth(token):
    return {'Authorization': f'Bearer {token}'}


async def _mk_trip(
    session, *, uae='11gt', trip_ativo=True, user_ativo=True, cartao=False
):
    user = UserFactory(unidade=uae)
    user.active = user_ativo
    session.add(user)
    await session.flush()
    trip = TripFactory(
        user_id=user.id,
        uae=uae,
        active=trip_ativo,
        func='pil',
        proj='kc-390' if uae == '11gt' else 'c-130',
    )
    session.add(trip)
    if cartao:
        session.add(Cartao(user_id=user.id, **CARTAO_BASE))
    await session.commit()
    return user, trip


async def _cartao_de(session, user_id):
    """Relê o cartão do banco (`populate_existing` ignora o identity map)."""
    return await session.scalar(
        select(Cartao)
        .where(Cartao.user_id == user_id)
        .execution_options(populate_existing=True)
    )


# ── PUT /{trip_id} (upsert) ────────────────────────────────────────


async def test_upsert_cria_cartao(client, session, token):
    user, trip = await _mk_trip(session)
    assert await _cartao_de(session, user.id) is None

    resp = await client.put(
        f'{URL}{trip.id}', json=PAYLOAD, headers=_auth(token)
    )

    assert resp.status_code == HTTPStatus.OK
    assert resp.json()['message'] == 'Cartao cadastrado com sucesso'
    cartao = await _cartao_de(session, user.id)
    assert cartao is not None
    assert cartao.ptai_validade == date(2027, 1, 1)
    assert cartao.cvi_validade == date(2027, 4, 4)
    assert cartao.hab_ingles == 'B2'
    assert cartao.val_ingles == date(2027, 6, 6)
    # O que não foi enviado nasce nulo.
    assert cartao.tai_s_validade is None
    assert cartao.tai_s1_validade is None
    assert cartao.hab_espanhol is None
    assert cartao.val_espanhol is None


async def test_upsert_atualiza_cartao_existente(client, session, token):
    user, trip = await _mk_trip(session, cartao=True)
    id_antes = (await _cartao_de(session, user.id)).id

    resp = await client.put(
        f'{URL}{trip.id}', json=PAYLOAD, headers=_auth(token)
    )

    assert resp.status_code == HTTPStatus.OK
    assert resp.json()['message'] == 'Cartao atualizado com sucesso'
    cartao = await _cartao_de(session, user.id)
    assert cartao.id == id_antes  # atualizou a linha, não criou outra
    assert cartao.ptai_validade == date(2027, 1, 1)
    assert cartao.hab_ingles == 'B2'
    assert cartao.val_ingles == date(2027, 6, 6)


async def test_upsert_parcial_preserva_o_que_nao_foi_enviado(
    client, session, token
):
    user, trip = await _mk_trip(session, cartao=True)

    resp = await client.put(
        f'{URL}{trip.id}',
        json={'cvi_validade': '2030-12-31'},
        headers=_auth(token),
    )

    assert resp.status_code == HTTPStatus.OK
    cartao = await _cartao_de(session, user.id)
    assert cartao.cvi_validade == date(2030, 12, 31)
    for campo, valor in CARTAO_BASE.items():
        if campo != 'cvi_validade':
            assert getattr(cartao, campo) == valor, campo


async def test_upsert_null_explicito_limpa_o_campo(client, session, token):
    user, trip = await _mk_trip(session, cartao=True)

    resp = await client.put(
        f'{URL}{trip.id}',
        json={'hab_espanhol': None, 'val_espanhol': None},
        headers=_auth(token),
    )

    assert resp.status_code == HTTPStatus.OK
    cartao = await _cartao_de(session, user.id)
    assert cartao.hab_espanhol is None
    assert cartao.val_espanhol is None
    assert cartao.hab_ingles == 'C2'


async def test_upsert_nao_toca_cartao_de_outro_tripulante(
    client, session, token
):
    _, trip = await _mk_trip(session)
    vizinho, _ = await _mk_trip(session, cartao=True)

    resp = await client.put(
        f'{URL}{trip.id}', json=PAYLOAD, headers=_auth(token)
    )

    assert resp.status_code == HTTPStatus.OK
    cartao = await _cartao_de(session, vizinho.id)
    assert cartao.ptai_validade == CARTAO_BASE['ptai_validade']
    assert cartao.hab_ingles == 'C2'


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
    assert await _cartao_de(session, user.id) is None


async def test_upsert_cross_org_404_e_nao_grava(client, session, token):
    user, trip = await _mk_trip(session, uae='1gt')

    resp = await client.put(
        f'{URL}{trip.id}', json=PAYLOAD, headers=_auth(token)
    )

    assert resp.status_code == HTTPStatus.NOT_FOUND
    assert resp.json()['message'] == 'Tripulante não encontrado'
    assert await _cartao_de(session, user.id) is None


async def test_upsert_cross_org_nao_altera_cartao_existente(
    client, session, token
):
    user, trip = await _mk_trip(session, uae='1gt', cartao=True)

    resp = await client.put(
        f'{URL}{trip.id}', json=PAYLOAD, headers=_auth(token)
    )

    assert resp.status_code == HTTPStatus.NOT_FOUND
    cartao = await _cartao_de(session, user.id)
    for campo, valor in CARTAO_BASE.items():
        assert getattr(cartao, campo) == valor, campo


@pytest.mark.parametrize(
    'corpo',
    [
        {'val_espanhol': '2027-01-01'},
        {'val_ingles': '2027-01-01'},
        {'val_ingles': '2027-01-01', 'hab_ingles': None},
        {'hab_ingles': 'D1'},
        {'hab_espanhol': 'b1'},
        {'cvi_validade': 'amanha'},
        {'ptai_validade': '2027-02-30'},
    ],
)
async def test_upsert_payload_invalido_422_e_nao_grava(
    client, session, token, corpo
):
    user, trip = await _mk_trip(session)

    resp = await client.put(
        f'{URL}{trip.id}', json=corpo, headers=_auth(token)
    )

    assert resp.status_code == HTTPStatus.UNPROCESSABLE_ENTITY
    assert await _cartao_de(session, user.id) is None


async def test_upsert_invalido_nao_altera_cartao_existente(
    client, session, token
):
    user, trip = await _mk_trip(session, cartao=True)

    resp = await client.put(
        f'{URL}{trip.id}',
        json={
            'cvi_validade': '2030-01-01',
            'val_ingles': None,
            'hab_ingles': 'X',
        },
        headers=_auth(token),
    )

    assert resp.status_code == HTTPStatus.UNPROCESSABLE_ENTITY
    cartao = await _cartao_de(session, user.id)
    assert cartao.cvi_validade == CARTAO_BASE['cvi_validade']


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
    assert await _cartao_de(session, user.id) is None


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
    assert await _cartao_de(session, user.id) is None


async def test_upsert_so_com_create_nao_atualiza_403(
    client, session, ator, conceder, token_ator
):
    """Granularidade: editar existente exige 'update', não basta 'create'."""
    await conceder(ator, RESOURCE, 'create')
    user, trip = await _mk_trip(session, cartao=True)

    resp = await client.put(
        f'{URL}{trip.id}', json=PAYLOAD, headers=_auth(await token_ator())
    )

    assert resp.status_code == HTTPStatus.FORBIDDEN
    cartao = await _cartao_de(session, user.id)
    assert cartao.ptai_validade == CARTAO_BASE['ptai_validade']


async def test_upsert_com_create_cadastra(
    client, session, ator, conceder, token_ator
):
    await conceder(ator, RESOURCE, 'create')
    user, trip = await _mk_trip(session)

    resp = await client.put(
        f'{URL}{trip.id}', json=PAYLOAD, headers=_auth(await token_ator())
    )

    assert resp.status_code == HTTPStatus.OK
    assert await _cartao_de(session, user.id) is not None


async def test_upsert_com_update_atualiza(
    client, session, ator, conceder, token_ator
):
    await conceder(ator, RESOURCE, 'update')
    user, trip = await _mk_trip(session, cartao=True)

    resp = await client.put(
        f'{URL}{trip.id}', json=PAYLOAD, headers=_auth(await token_ator())
    )

    assert resp.status_code == HTTPStatus.OK
    cartao = await _cartao_de(session, user.id)
    assert cartao.ptai_validade == date(2027, 1, 1)


async def test_upsert_sem_permissao_alvo_de_outra_org_segue_404(
    client, session, token_sem_perm
):
    """O 404 do alvo vem antes do 403: tripulante de outra org segue 404."""
    _, trip = await _mk_trip(session, uae='1gt')

    resp = await client.put(
        f'{URL}{trip.id}', json=PAYLOAD, headers=_auth(token_sem_perm)
    )

    assert resp.status_code == HTTPStatus.NOT_FOUND


# ── DELETE /{trip_id} ──────────────────────────────────────────────


async def test_delete_remove_cartao(client, session, token):
    user, trip = await _mk_trip(session, cartao=True)

    resp = await client.delete(f'{URL}{trip.id}', headers=_auth(token))

    assert resp.status_code == HTTPStatus.OK
    assert resp.json()['message'] == 'Cartão removido com sucesso'
    assert await _cartao_de(session, user.id) is None


async def test_delete_preserva_cartao_de_outros(client, session, token):
    _, trip = await _mk_trip(session, cartao=True)
    vizinho, _ = await _mk_trip(session, cartao=True)
    outra_org, _ = await _mk_trip(session, uae='1gt', cartao=True)

    resp = await client.delete(f'{URL}{trip.id}', headers=_auth(token))

    assert resp.status_code == HTTPStatus.OK
    assert await _cartao_de(session, vizinho.id) is not None
    assert await _cartao_de(session, outra_org.id) is not None


async def test_delete_preserva_o_tripulante(client, session, token):
    user, trip = await _mk_trip(session, cartao=True)

    resp = await client.delete(f'{URL}{trip.id}', headers=_auth(token))

    assert resp.status_code == HTTPStatus.OK
    assert await _cartao_de(session, user.id) is None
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
    user, trip = await _mk_trip(session, trip_ativo=False, cartao=True)

    resp = await client.delete(f'{URL}{trip.id}', headers=_auth(token))

    assert resp.status_code == HTTPStatus.NOT_FOUND
    assert resp.json()['message'] == 'Tripulante não encontrado'
    assert await _cartao_de(session, user.id) is not None


async def test_delete_sem_cartao_404(client, session, token):
    _, trip = await _mk_trip(session)

    resp = await client.delete(f'{URL}{trip.id}', headers=_auth(token))

    assert resp.status_code == HTTPStatus.NOT_FOUND
    assert resp.json()['message'] == 'Cartão não encontrado'


async def test_delete_sem_permissao_403_e_preserva(
    client, session, token_sem_perm
):
    user, trip = await _mk_trip(session, cartao=True)

    resp = await client.delete(
        f'{URL}{trip.id}', headers=_auth(token_sem_perm)
    )

    assert resp.status_code == HTTPStatus.FORBIDDEN
    assert await _cartao_de(session, user.id) is not None


async def test_delete_com_permissao_delete(
    client, session, ator, conceder, token_ator
):
    await conceder(ator, RESOURCE, 'delete')
    user, trip = await _mk_trip(session, cartao=True)

    resp = await client.delete(
        f'{URL}{trip.id}', headers=_auth(await token_ator())
    )

    assert resp.status_code == HTTPStatus.OK
    assert await _cartao_de(session, user.id) is None


async def test_delete_sem_token_401(client, session):
    _, trip = await _mk_trip(session, cartao=True)

    resp = await client.delete(f'{URL}{trip.id}')

    assert resp.status_code == HTTPStatus.UNAUTHORIZED


async def test_delete_sem_org_ativa_400(client, session, token_sistema):
    user, trip = await _mk_trip(session, cartao=True)

    resp = await client.delete(f'{URL}{trip.id}', headers=_auth(token_sistema))

    assert resp.status_code == HTTPStatus.BAD_REQUEST
    assert await _cartao_de(session, user.id) is not None


# ── GET /orfaos ────────────────────────────────────────────────────


async def test_orfaos_lista_so_inativos_com_cartao(client, session, token):
    orfao, _ = await _mk_trip(session, user_ativo=False, cartao=True)
    await _mk_trip(session, user_ativo=False)  # inativo sem cartão
    await _mk_trip(session, cartao=True)  # ativo com cartão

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
    alvo, _ = await _mk_trip(session, user_ativo=False, cartao=True)
    nao_selecionado, _ = await _mk_trip(session, user_ativo=False, cartao=True)

    resp = await _delete_orfaos(client, token, [alvo.id])

    assert resp.status_code == HTTPStatus.OK
    assert resp.json()['data']['deleted'] == 1
    assert resp.json()['message'] == '1 cartao(oes) de instrucao removido(s)'
    assert await _cartao_de(session, alvo.id) is None
    assert await _cartao_de(session, nao_selecionado.id) is not None


async def test_delete_orfaos_remove_varios(client, session, token):
    a, _ = await _mk_trip(session, user_ativo=False, cartao=True)
    b, _ = await _mk_trip(session, user_ativo=False, cartao=True)

    resp = await _delete_orfaos(client, token, [a.id, b.id])

    assert resp.json()['data']['deleted'] == 2
    assert await _cartao_de(session, a.id) is None
    assert await _cartao_de(session, b.id) is None


async def test_delete_orfaos_nao_remove_de_militar_ativo(
    client, session, token
):
    ativo, _ = await _mk_trip(session, cartao=True)

    resp = await _delete_orfaos(client, token, [ativo.id])

    assert resp.status_code == HTTPStatus.OK
    assert resp.json()['data']['deleted'] == 0
    assert await _cartao_de(session, ativo.id) is not None


async def test_delete_orfaos_ignora_id_inexistente(client, session, token):
    alvo, _ = await _mk_trip(session, user_ativo=False, cartao=True)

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
    alvo, _ = await _mk_trip(session, user_ativo=False, cartao=True)

    resp = await _delete_orfaos(client, await token_ator(), [alvo.id])

    assert resp.status_code == HTTPStatus.OK
    assert await _cartao_de(session, alvo.id) is None
