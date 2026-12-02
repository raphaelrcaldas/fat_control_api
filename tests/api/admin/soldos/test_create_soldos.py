"""
Testes para o endpoint POST /admin/soldos/.

Este endpoint cria um novo registro de soldo.
Requer autenticacao.
"""

from datetime import date, timedelta
from http import HTTPStatus

import pytest
from sqlalchemy import and_
from sqlalchemy.future import select

from fcontrol_api.models.shared.posto_grad import Soldo

pytestmark = pytest.mark.anyio


async def test_create_soldo_success(client, session, token_sistema):
    """Testa criacao de soldo com sucesso."""
    soldo_data = {
        'pg': 'cb',
        'data_inicio': date.today().isoformat(),
        'valor': 4500.00,
    }

    response = await client.post(
        '/admin/soldos/',
        headers={'Authorization': f'Bearer {token_sistema}'},
        json=soldo_data,
    )

    assert response.status_code == HTTPStatus.CREATED
    resp = response.json()
    assert resp['status'] == 'success'
    data = resp['data']
    assert data['pg'] == 'cb'
    assert data['valor'] == 4500.00
    assert 'id' in data

    # Verifica no banco
    db_soldo = await session.scalar(
        select(Soldo).where(Soldo.id == data['id'])
    )
    assert db_soldo is not None
    assert db_soldo.valor == 4500.00


async def test_create_soldo_with_data_fim(client, session, token_sistema):
    """Testa criacao de soldo com data_fim."""
    today = date.today()
    soldo_data = {
        'pg': '2s',
        'data_inicio': today.isoformat(),
        'data_fim': (today + timedelta(days=365)).isoformat(),
        'valor': 6000.00,
    }

    response = await client.post(
        '/admin/soldos/',
        headers={'Authorization': f'Bearer {token_sistema}'},
        json=soldo_data,
    )

    assert response.status_code == HTTPStatus.CREATED
    resp = response.json()
    assert resp['status'] == 'success'
    data = resp['data']
    assert data['data_fim'] == (today + timedelta(days=365)).isoformat()


async def test_create_soldo_invalid_posto(client, token_sistema):
    """Testa que posto/graduacao invalido falha."""
    soldo_data = {
        'pg': 'XX',  # Posto invalido
        'data_inicio': date.today().isoformat(),
        'valor': 5000.00,
    }

    response = await client.post(
        '/admin/soldos/',
        headers={'Authorization': f'Bearer {token_sistema}'},
        json=soldo_data,
    )

    assert response.status_code == HTTPStatus.BAD_REQUEST
    assert 'Posto/Graduação inválido' in response.json()['message']


async def test_create_soldo_data_fim_before_data_inicio(client, token_sistema):
    """Testa que data_fim <= data_inicio falha."""
    today = date.today()
    soldo_data = {
        'pg': 'cb',
        'data_inicio': today.isoformat(),
        'data_fim': (today - timedelta(days=1)).isoformat(),
        'valor': 5000.00,
    }

    response = await client.post(
        '/admin/soldos/',
        headers={'Authorization': f'Bearer {token_sistema}'},
        json=soldo_data,
    )

    assert response.status_code == HTTPStatus.BAD_REQUEST
    assert 'Data fim deve ser maior' in response.json()['message']


async def test_create_soldo_data_fim_equal_data_inicio(client, token_sistema):
    """Testa que data_fim == data_inicio falha."""
    today = date.today()
    soldo_data = {
        'pg': 'cb',
        'data_inicio': today.isoformat(),
        'data_fim': today.isoformat(),
        'valor': 5000.00,
    }

    response = await client.post(
        '/admin/soldos/',
        headers={'Authorization': f'Bearer {token_sistema}'},
        json=soldo_data,
    )

    assert response.status_code == HTTPStatus.BAD_REQUEST
    assert 'Data fim deve ser maior' in response.json()['message']


async def test_create_soldo_without_token(client):
    """Testa que requisicao sem token_sistema falha."""
    soldo_data = {
        'pg': 'cb',
        'data_inicio': date.today().isoformat(),
        'valor': 5000.00,
    }

    response = await client.post('/admin/soldos/', json=soldo_data)

    assert response.status_code == HTTPStatus.UNAUTHORIZED


async def test_create_soldo_missing_required_field(client, token_sistema):
    """Testa que campo obrigatorio faltando falha."""
    # Falta o campo 'valor'
    soldo_data = {
        'pg': 'cb',
        'data_inicio': date.today().isoformat(),
    }

    response = await client.post(
        '/admin/soldos/',
        headers={'Authorization': f'Bearer {token_sistema}'},
        json=soldo_data,
    )

    assert response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY


async def test_create_soldo_valor_zero_fails(client, token_sistema):
    """Testa que valor zero falha (schema exige valor > 0)."""
    soldo_data = {
        'pg': 'cb',
        'data_inicio': date.today().isoformat(),
        'valor': 0,
    }

    response = await client.post(
        '/admin/soldos/',
        headers={'Authorization': f'Bearer {token_sistema}'},
        json=soldo_data,
    )

    assert response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY


async def test_create_soldo_valor_negative_fails(client, token_sistema):
    """Testa que valor negativo falha."""
    soldo_data = {
        'pg': 'cb',
        'data_inicio': date.today().isoformat(),
        'valor': -100.00,
    }

    response = await client.post(
        '/admin/soldos/',
        headers={'Authorization': f'Bearer {token_sistema}'},
        json=soldo_data,
    )

    assert response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY


async def test_create_soldo_auto_close_previous(
    client, session, token_sistema
):
    """Testa que criar novo soldo fecha o anterior."""
    today = date.today()

    novo_data = {
        'pg': 'cb',
        'valor': 3200.00,
        'data_inicio': (today + timedelta(days=30)).isoformat(),
    }

    response = await client.post(
        '/admin/soldos/',
        headers={'Authorization': f'Bearer {token_sistema}'},
        json=novo_data,
    )

    assert response.status_code == HTTPStatus.CREATED

    anterior = await session.scalar(
        select(Soldo).where(
            and_(
                Soldo.pg == 'cb',
                Soldo.valor == 2869.00,
            )
        )
    )
    assert anterior is not None
    expected_fim = today + timedelta(days=30) - timedelta(days=1)
    assert anterior.data_fim == expected_fim


async def test_create_soldo_auto_close_validation_error(
    client, session, token_sistema
):
    """Testa erro quando novo soldo comeca antes do vigente."""
    aberto = await session.scalar(
        select(Soldo).where(Soldo.pg == 'cb', Soldo.data_fim.is_(None))
    )
    assert aberto is not None

    novo_data = {
        'pg': 'cb',
        'valor': 3200.00,
        'data_inicio': '2025-12-31',
    }

    response = await client.post(
        '/admin/soldos/',
        headers={'Authorization': f'Bearer {token_sistema}'},
        json=novo_data,
    )

    assert response.status_code == HTTPStatus.BAD_REQUEST
    msg = response.json()['message']
    assert 'precisa começar pelo menos dois dias depois' in msg
    assert f'({aberto.data_inicio.strftime("%d/%m/%Y")})' in msg


async def test_create_soldo_sobreposicao_banda_fechada_conflito(
    client, session, token_sistema
):
    """Criar faixa que sobrepoe uma banda fechada existente -> 409.

    Fecha a vigencia aberta do seed cb (vira banda [2026-01-01, 2026-12-31]),
    de modo que nao haja periodo aberto para o auto-close fechar. Em seguida,
    POST de uma faixa que cai dentro dessa banda deve ser barrado pela rede
    de seguranca.
    """
    # Fecha validamente o periodo aberto do seed cb (data_inicio < data_fim).
    seed_cb = await session.scalar(
        select(Soldo).where(and_(Soldo.pg == 'cb', Soldo.data_fim.is_(None)))
    )
    seed_cb.data_fim = date(2026, 12, 31)
    await session.commit()

    novo_data = {
        'pg': 'cb',
        'valor': 3100.00,
        'data_inicio': '2026-06-01',
        'data_fim': '2026-09-30',
    }

    response = await client.post(
        '/admin/soldos/',
        headers={'Authorization': f'Bearer {token_sistema}'},
        json=novo_data,
    )

    assert response.status_code == HTTPStatus.CONFLICT
    assert 'sobrep' in response.json()['message'].lower()


async def test_create_soldo_no_auto_close_different_pg(
    client, session, token_sistema
):
    """Testa que auto-close nao afeta PGs diferentes."""
    today = date.today()

    soldo_cb = await session.scalar(
        select(Soldo).where(
            and_(
                Soldo.pg == 'cb',
                Soldo.data_fim.is_(None),
            )
        )
    )
    assert soldo_cb is not None

    novo_data = {
        'pg': '2s',
        'valor': 5500.00,
        'data_inicio': (today + timedelta(days=30)).isoformat(),
    }

    response = await client.post(
        '/admin/soldos/',
        headers={'Authorization': f'Bearer {token_sistema}'},
        json=novo_data,
    )

    assert response.status_code == HTTPStatus.CREATED

    await session.refresh(soldo_cb)
    assert soldo_cb.data_fim is None


async def test_create_soldo_um_dia_depois_do_inicio_vigente_400(
    client, session, token_sistema
):
    """Começar no dia seguinte ao início do soldo aberto deixaria o
    anterior com `data_fim == data_inicio` (viola a restrição da tabela):
    é 400, não 500."""
    aberto = await session.scalar(
        select(Soldo).where(Soldo.pg == 'cb', Soldo.data_fim.is_(None))
    )
    assert aberto is not None
    inicio = aberto.data_inicio

    response = await client.post(
        '/admin/soldos/',
        headers={'Authorization': f'Bearer {token_sistema}'},
        json={
            'pg': 'cb',
            'valor': 1100,
            'data_inicio': (inicio + timedelta(days=1)).isoformat(),
        },
    )

    assert response.status_code == HTTPStatus.BAD_REQUEST
    msg = response.json()['message']
    assert 'precisa começar pelo menos dois dias depois' in msg
    assert f'({inicio.strftime("%d/%m/%Y")})' in msg
