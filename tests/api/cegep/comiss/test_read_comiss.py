"""
Testes para os endpoints GET /cegep/comiss/.

Endpoints:
- GET /cegep/comiss/ - Lista comissionamentos com filtros
- GET /cegep/comiss/{comiss_id} - Detalhes com missoes

Requer autenticacao.
"""

from datetime import date, datetime, timedelta
from http import HTTPStatus

import pytest

from tests.factories import ComissFactory, FragMisFactory, UserFragFactory

pytestmark = pytest.mark.anyio


# ============================================================
# GET /cegep/comiss/ - Listar comissionamentos
# ============================================================


async def test_list_comiss_empty(client, token):
    """Testa listagem vazia."""
    response = await client.get(
        '/cegep/comiss/',
        headers={'Authorization': f'Bearer {token}'},
    )

    assert response.status_code == HTTPStatus.OK
    resp = response.json()
    assert resp['status'] == 'success'
    assert resp['data'] == []


async def test_list_comiss_success(client, session, token, users):
    """Testa listagem de comissionamentos."""
    user, other_user = users

    # Cria comissionamentos
    comiss1 = ComissFactory(user_id=user.id)
    comiss2 = ComissFactory(user_id=other_user.id, status='fechado')
    session.add_all([comiss1, comiss2])
    await session.commit()

    response = await client.get(
        '/cegep/comiss/',
        headers={'Authorization': f'Bearer {token}'},
    )

    assert response.status_code == HTTPStatus.OK
    resp = response.json()
    assert len(resp['data']) == 2


async def test_list_comiss_tipo_trata_dias_zerados_como_sem_periodo(
    client, session, token, users
):
    """`dias_cumprir=0` é comissionamento por valor, como no fechamento."""
    user, other_user = users
    por_dias = ComissFactory(user_id=user.id, dias_cumprir=30)
    zerado = ComissFactory(user_id=other_user.id, dias_cumprir=0)
    session.add_all([por_dias, zerado])
    await session.commit()

    async def ids(tipo):
        response = await client.get(
            '/cegep/comiss/',
            params={'tipo': tipo},
            headers={'Authorization': f'Bearer {token}'},
        )
        assert response.status_code == HTTPStatus.OK
        return {item['id'] for item in response.json()['data']}

    assert await ids('periodo') == {por_dias.id}
    assert await ids('comparativo') == {zerado.id}


async def test_list_comiss_filter_by_user_id(client, session, token, users):
    """Testa filtro por user_id."""
    user, other_user = users

    comiss1 = ComissFactory(user_id=user.id)
    comiss2 = ComissFactory(user_id=other_user.id, status='fechado')
    session.add_all([comiss1, comiss2])
    await session.commit()

    response = await client.get(
        f'/cegep/comiss/?user_id={user.id}',
        headers={'Authorization': f'Bearer {token}'},
    )

    assert response.status_code == HTTPStatus.OK
    resp = response.json()
    assert len(resp['data']) == 1
    assert resp['data'][0]['user']['id'] == user.id


async def test_list_comiss_filter_by_status(client, session, token, users):
    """Testa filtro por status."""
    user, other_user = users

    comiss_aberto = ComissFactory(user_id=user.id, status='aberto')
    comiss_fechado = ComissFactory(user_id=other_user.id, status='fechado')
    session.add_all([comiss_aberto, comiss_fechado])
    await session.commit()

    # Filtra abertos
    response = await client.get(
        '/cegep/comiss/?status=aberto',
        headers={'Authorization': f'Bearer {token}'},
    )

    assert response.status_code == HTTPStatus.OK
    resp = response.json()
    assert len(resp['data']) == 1
    assert resp['data'][0]['status'] == 'aberto'


async def test_list_comiss_fechado_sem_pagina_completo(
    client, session, token, users
):
    """Consumidores sem paginação continuam recebendo a lista completa."""
    user, other_user = users
    today = date.today()

    # Cria 25 comissionamentos fechados (mais que uma página de 20)
    comiss_list = []
    for i in range(25):
        comiss = ComissFactory(
            user_id=user.id if i % 2 == 0 else other_user.id,
            status='fechado',
            data_ab=today - timedelta(days=365 + i * 100),
            data_fc=today - timedelta(days=275 + i * 100),
        )
        comiss_list.append(comiss)

    session.add_all(comiss_list)
    await session.commit()

    # Sem página explícita, não pode haver corte silencioso do histórico.
    response = await client.get(
        '/cegep/comiss/?status=fechado',
        headers={'Authorization': f'Bearer {token}'},
    )

    assert response.status_code == HTTPStatus.OK
    resp = response.json()
    assert len(resp['data']) == 25


async def test_list_comiss_filter_by_search(client, session, token, users):
    """Testa filtro por nome_guerra."""
    user, other_user = users

    comiss = ComissFactory(user_id=user.id)
    session.add(comiss)
    await session.commit()

    # Busca pelo nome_guerra do usuario
    response = await client.get(
        f'/cegep/comiss/?search={user.nome_guerra}',
        headers={'Authorization': f'Bearer {token}'},
    )

    assert response.status_code == HTTPStatus.OK
    resp = response.json()
    assert len(resp['data']) >= 1
    assert resp['data'][0]['user']['nome_guerra'] == user.nome_guerra


async def test_list_comiss_includes_cache_values(
    client, session, token, users
):
    """Testa que listagem inclui valores do cache."""
    user, _ = users

    comiss = ComissFactory(user_id=user.id)
    session.add(comiss)
    await session.commit()

    response = await client.get(
        '/cegep/comiss/',
        headers={'Authorization': f'Bearer {token}'},
    )

    assert response.status_code == HTTPStatus.OK
    data = response.json()['data'][0]

    # Verifica campos de cache presentes
    assert 'dias_comp' in data
    assert 'diarias_comp' in data
    assert 'vals_comp' in data
    assert 'modulo' in data
    assert 'completude' in data
    assert 'missoes_count' in data


async def test_list_comiss_without_token(client):
    """Testa que requisicao sem token falha."""
    response = await client.get('/cegep/comiss/')

    assert response.status_code == HTTPStatus.UNAUTHORIZED


# ============================================================
# GET /cegep/comiss/{comiss_id} - Detalhes com missoes
# ============================================================


async def test_get_comiss_by_id_success(client, session, token, users):
    """Testa busca de comissionamento por ID."""
    user, _ = users

    comiss = ComissFactory(user_id=user.id)
    session.add(comiss)
    await session.commit()
    await session.refresh(comiss)

    response = await client.get(
        f'/cegep/comiss/{comiss.id}',
        headers={'Authorization': f'Bearer {token}'},
    )

    assert response.status_code == HTTPStatus.OK
    resp = response.json()
    assert resp['status'] == 'success'
    assert resp['data']['id'] == comiss.id
    assert resp['data']['user']['id'] == user.id
    assert 'missoes' in resp['data']


async def test_get_comiss_by_id_not_found(client, token):
    """Testa busca de comissionamento inexistente."""
    response = await client.get(
        '/cegep/comiss/99999',
        headers={'Authorization': f'Bearer {token}'},
    )

    assert response.status_code == HTTPStatus.NOT_FOUND
    resp = response.json()
    assert 'encontrado' in resp['message'].lower()


async def test_get_comiss_by_id_includes_missoes(
    client, session, token, users
):
    """Testa que detalhes incluem missoes vinculadas."""
    user, _ = users
    today = date.today()

    # Cria comissionamento
    comiss = ComissFactory(
        user_id=user.id,
        data_ab=today - timedelta(days=30),
        data_fc=today + timedelta(days=60),
    )
    session.add(comiss)
    await session.commit()
    await session.refresh(comiss)

    # Cria missao dentro do periodo do comissionamento
    afast = datetime.now() - timedelta(days=10)
    regres = datetime.now() - timedelta(days=7)

    missao = FragMisFactory(afast=afast, regres=regres)
    session.add(missao)
    await session.commit()
    await session.refresh(missao)

    # Vincula usuario a missao como comissionado
    user_frag = UserFragFactory(
        frag_id=missao.id,
        user_id=user.id,
        sit='c',
        p_g=user.p_g,
    )
    session.add(user_frag)
    await session.commit()

    response = await client.get(
        f'/cegep/comiss/{comiss.id}',
        headers={'Authorization': f'Bearer {token}'},
    )

    assert response.status_code == HTTPStatus.OK
    resp = response.json()
    assert 'missoes' in resp['data']
    assert isinstance(resp['data']['missoes'], list)


async def test_get_comiss_by_id_mesmo_afastamento_ordena_por_id(
    client, session, token, users
):
    """Missoes com o mesmo afastamento saem sempre na mesma ordem."""
    user, _ = users
    today = date.today()
    comiss = ComissFactory(
        user_id=user.id,
        data_ab=today - timedelta(days=30),
        data_fc=today + timedelta(days=60),
    )
    afast = datetime.now() - timedelta(days=10)
    missoes = [
        FragMisFactory(afast=afast, regres=afast + timedelta(days=3))
        for _ in range(3)
    ]
    session.add_all([comiss, *missoes])
    await session.flush()
    session.add_all([
        UserFragFactory(frag_id=m.id, user_id=user.id, sit='c', p_g=user.p_g)
        for m in missoes
    ])
    await session.commit()
    ids = sorted(m.id for m in missoes)

    # regravar a primeira muda a posicao fisica dela na tabela
    primeira = next(m for m in missoes if m.id == ids[0])
    primeira.obs = 'regravada'
    await session.commit()

    response = await client.get(
        f'/cegep/comiss/{comiss.id}',
        headers={'Authorization': f'Bearer {token}'},
    )

    assert response.status_code == HTTPStatus.OK
    assert [m['id'] for m in response.json()['data']['missoes']] == ids


async def test_get_comiss_by_id_without_token(client, session, users):
    """Testa que requisicao sem token falha."""
    user, _ = users

    comiss = ComissFactory(user_id=user.id)
    session.add(comiss)
    await session.commit()
    await session.refresh(comiss)

    response = await client.get(f'/cegep/comiss/{comiss.id}')

    assert response.status_code == HTTPStatus.UNAUTHORIZED


async def test_read_comiss_legado_fora_do_contrato_de_escrita(
    client, session, token, users
):
    """Registro antigo (quantidade 3, documento vazio) segue legível."""
    user, _ = users
    comiss = ComissFactory(user_id=user.id, qtd_aj_ab=3.0, doc_prop='')
    session.add(comiss)
    await session.commit()
    headers = {'Authorization': f'Bearer {token}'}

    lista = await client.get('/cegep/comiss/', headers=headers)
    detalhe = await client.get(f'/cegep/comiss/{comiss.id}', headers=headers)

    assert lista.status_code == HTTPStatus.OK, lista.text
    assert detalhe.status_code == HTTPStatus.OK, detalhe.text
    for item in (lista.json()['data'][0], detalhe.json()['data']):
        assert item['qtd_aj_ab'] == 3.0
        assert not item['doc_prop']
