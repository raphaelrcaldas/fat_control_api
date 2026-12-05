"""Testes dos cargos institucionais da unidade (`/config/cargos`).

O titular de cada cargo assina os documentos da org. A leitura é livre (quem
exporta a Ordem de Missão precisa dos titulares); escrever exige admin da
org ativa, e o titular tem de ser efetivo e ativo dela, com nome completo.
"""

from http import HTTPStatus

import pytest
from sqlalchemy import select

from fcontrol_api.models.shared.tenant import TenantCargo
from tests.factories import UserFactory

pytestmark = pytest.mark.anyio

URL = '/config/cargos'


def _auth(token: str) -> dict:
    return {'Authorization': f'Bearer {token}'}


async def _novo_user(session, **atributos):
    user = UserFactory(**{k: v for k, v in atributos.items() if k != 'ativo'})
    if 'ativo' in atributos:
        user.active = atributos['ativo']
    session.add(user)
    await session.commit()
    await session.refresh(user)
    return user


# ============ GET /config/cargos ============


async def test_list_cargos_vazio(client, token):
    response = await client.get(URL, headers=_auth(token))

    assert response.status_code == HTTPStatus.OK
    assert response.json()['data'] == []


async def test_list_cargos_traz_titular_e_rotulo_ordenados(
    client, session, token
):
    comandante = await _novo_user(session)
    chefe = await _novo_user(session)
    for cargo, user in (
        ('comandante', comandante),
        ('chefe-operacoes', chefe),
    ):
        session.add(TenantCargo(uae='11gt', cargo=cargo, user_id=user.id))
    await session.commit()

    response = await client.get(URL, headers=_auth(token))

    assert response.status_code == HTTPStatus.OK
    data = response.json()['data']
    # Ordenado pelo valor do cargo ('chefe-operacoes' < 'comandante').
    assert [c['cargo'] for c in data] == ['chefe-operacoes', 'comandante']
    assert [c['label'] for c in data] == ['Operações', 'Comandante']
    assert data[0]['user']['id'] == chefe.id
    assert data[1]['user']['id'] == comandante.id
    assert data[1]['user']['nome_completo'] == comandante.nome_completo


async def test_list_cargos_nao_traz_cargo_de_outra_org(client, session, token):
    outro = await _novo_user(session, unidade='1gt')
    session.add(TenantCargo(uae='1gt', cargo='comandante', user_id=outro.id))
    await session.commit()

    response = await client.get(URL, headers=_auth(token))

    assert response.status_code == HTTPStatus.OK
    assert response.json()['data'] == []


async def test_list_cargos_leitura_livre_sem_gate_de_admin(
    client, token_sem_perm
):
    """A leitura não tem gate de admin (a Ordem de Missão a consome)."""
    response = await client.get(URL, headers=_auth(token_sem_perm))

    assert response.status_code == HTTPStatus.OK


async def test_list_cargos_sem_token_401(client):
    response = await client.get(URL)

    assert response.status_code == HTTPStatus.UNAUTHORIZED


async def test_list_cargos_sem_org_ativa_400(client, token_sistema):
    response = await client.get(URL, headers=_auth(token_sistema))

    assert response.status_code == HTTPStatus.BAD_REQUEST


# ============ PUT /config/cargos/{cargo} ============


async def test_set_cargo_cria_titular(client, session, token):
    titular = await _novo_user(session)

    response = await client.put(
        f'{URL}/comandante',
        headers=_auth(token),
        json={'user_id': titular.id},
    )

    assert response.status_code == HTTPStatus.OK
    body = response.json()
    assert body['message'] == 'Titular do cargo definido com sucesso'
    assert body['data']['cargo'] == 'comandante'
    assert body['data']['label'] == 'Comandante'
    assert body['data']['user']['id'] == titular.id
    vinculo = await session.scalar(
        select(TenantCargo).where(
            TenantCargo.uae == '11gt', TenantCargo.cargo == 'comandante'
        )
    )
    assert vinculo.user_id == titular.id


async def test_set_cargo_troca_titular_sem_duplicar_o_cargo(
    client, session, token
):
    antigo = await _novo_user(session)
    novo = await _novo_user(session)
    await client.put(
        f'{URL}/comandante',
        headers=_auth(token),
        json={'user_id': antigo.id},
    )

    response = await client.put(
        f'{URL}/comandante',
        headers=_auth(token),
        json={'user_id': novo.id},
    )

    assert response.status_code == HTTPStatus.OK
    assert response.json()['data']['user']['id'] == novo.id
    linhas = list(
        await session.scalars(
            select(TenantCargo).where(
                TenantCargo.uae == '11gt', TenantCargo.cargo == 'comandante'
            )
        )
    )
    assert [linha.user_id for linha in linhas] == [novo.id]


async def test_set_cargo_usuario_inexistente_404(client, token):
    response = await client.put(
        f'{URL}/comandante',
        headers=_auth(token),
        json={'user_id': 999999999},
    )

    assert response.status_code == HTTPStatus.NOT_FOUND
    assert response.json()['message'] == 'Usuário não encontrado'


async def test_set_cargo_usuario_de_outra_org_400(client, session, token):
    de_fora = await _novo_user(session, unidade='1gt')

    response = await client.put(
        f'{URL}/comandante',
        headers=_auth(token),
        json={'user_id': de_fora.id},
    )

    assert response.status_code == HTTPStatus.BAD_REQUEST
    assert (
        response.json()['message'] == 'Usuário não pertence a esta organização'
    )
    assert (
        await session.scalar(
            select(TenantCargo).where(TenantCargo.uae == '11gt')
        )
        is None
    )


async def test_set_cargo_usuario_inativo_400(client, session, token):
    inativo = await _novo_user(session, ativo=False)

    response = await client.put(
        f'{URL}/comandante',
        headers=_auth(token),
        json={'user_id': inativo.id},
    )

    assert response.status_code == HTTPStatus.BAD_REQUEST
    assert (
        response.json()['message']
        == 'Usuário inativo não pode ocupar um cargo'
    )


async def test_set_cargo_sem_nome_completo_400(client, session, token):
    sem_nome = await _novo_user(session, nome_completo=None)

    response = await client.put(
        f'{URL}/comandante',
        headers=_auth(token),
        json={'user_id': sem_nome.id},
    )

    assert response.status_code == HTTPStatus.BAD_REQUEST
    assert (
        response.json()['message']
        == 'Titular precisa ter o nome completo cadastrado para assinar '
        'documentos'
    )


async def test_set_cargo_invalido_422(client, session, token):
    titular = await _novo_user(session)

    response = await client.put(
        f'{URL}/almirante',
        headers=_auth(token),
        json={'user_id': titular.id},
    )

    assert response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY


async def test_set_cargo_sem_user_id_422(client, token):
    response = await client.put(
        f'{URL}/comandante', headers=_auth(token), json={}
    )

    assert response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY


async def test_set_cargo_nao_mexe_no_cargo_de_outra_org(
    client, session, token
):
    de_fora = await _novo_user(session, unidade='1gt')
    session.add(TenantCargo(uae='1gt', cargo='comandante', user_id=de_fora.id))
    titular = await _novo_user(session)
    await session.commit()

    response = await client.put(
        f'{URL}/comandante',
        headers=_auth(token),
        json={'user_id': titular.id},
    )

    assert response.status_code == HTTPStatus.OK
    por_org = {
        c.uae: c.user_id
        for c in await session.scalars(
            select(TenantCargo).where(TenantCargo.cargo == 'comandante')
        )
    }
    assert por_org == {'1gt': de_fora.id, '11gt': titular.id}


async def test_set_cargo_sem_admin_403(client, session, token_sem_perm):
    titular = await _novo_user(session)

    response = await client.put(
        f'{URL}/comandante',
        headers=_auth(token_sem_perm),
        json={'user_id': titular.id},
    )

    assert response.status_code == HTTPStatus.FORBIDDEN
    assert response.json()['message'] == 'SCOPE_FORBIDDEN'
    assert (
        await session.scalar(
            select(TenantCargo).where(TenantCargo.uae == '11gt')
        )
        is None
    )


# ============ DELETE /config/cargos/{cargo} ============


async def test_remove_cargo_ok(client, session, token):
    titular = await _novo_user(session)
    session.add(
        TenantCargo(uae='11gt', cargo='comandante', user_id=titular.id)
    )
    await session.commit()

    response = await client.delete(f'{URL}/comandante', headers=_auth(token))

    assert response.status_code == HTTPStatus.OK
    assert (
        response.json()['message'] == 'Titular do cargo removido com sucesso'
    )
    assert (
        await session.scalar(
            select(TenantCargo).where(TenantCargo.uae == '11gt')
        )
        is None
    )


async def test_remove_cargo_nao_atribuido_404(client, token):
    response = await client.delete(f'{URL}/comandante', headers=_auth(token))

    assert response.status_code == HTTPStatus.NOT_FOUND
    assert (
        response.json()['message'] == 'Cargo não atribuído nesta organização'
    )


async def test_remove_cargo_de_outra_org_404_e_preserva(
    client, session, token
):
    de_fora = await _novo_user(session, unidade='1gt')
    outro = TenantCargo(uae='1gt', cargo='comandante', user_id=de_fora.id)
    session.add(outro)
    await session.commit()

    response = await client.delete(f'{URL}/comandante', headers=_auth(token))

    assert response.status_code == HTTPStatus.NOT_FOUND
    assert await session.get(TenantCargo, outro.id) is not None


async def test_remove_cargo_invalido_422(client, token):
    response = await client.delete(f'{URL}/almirante', headers=_auth(token))

    assert response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY


async def test_remove_cargo_sem_admin_403_e_preserva(
    client, session, token_sem_perm
):
    titular = await _novo_user(session)
    vinculo = TenantCargo(uae='11gt', cargo='comandante', user_id=titular.id)
    session.add(vinculo)
    await session.commit()

    response = await client.delete(
        f'{URL}/comandante', headers=_auth(token_sem_perm)
    )

    assert response.status_code == HTTPStatus.FORBIDDEN
    assert response.json()['message'] == 'SCOPE_FORBIDDEN'
    assert await session.get(TenantCargo, vinculo.id) is not None
