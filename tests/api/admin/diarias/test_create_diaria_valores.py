"""
Testes para o endpoint POST /admin/diarias/valores/.

Este endpoint cria um novo valor de diaria.
Requer autenticacao.
"""

from datetime import date, timedelta
from http import HTTPStatus

import pytest
from sqlalchemy.future import select

from fcontrol_api.models.cegep.diarias import DiariaValor
from tests.factories import DiariaValorFactory

pytestmark = pytest.mark.anyio


async def test_create_diaria_valor_success(client, session, token_sistema):
    """Testa criacao de valor de diaria com sucesso."""
    valor_data = {
        'grupo_pg': 1,
        'grupo_cid': 1,
        'valor': 320.00,
        'data_inicio': date.today().isoformat(),
    }

    response = await client.post(
        '/admin/diarias/valores/',
        headers={'Authorization': f'Bearer {token_sistema}'},
        json=valor_data,
    )

    assert response.status_code == HTTPStatus.CREATED
    resp = response.json()
    assert resp['status'] == 'success'
    data = resp['data']
    assert data['grupo_pg'] == 1
    assert data['grupo_cid'] == 1
    assert data['valor'] == 320.00
    assert data['status'] == 'vigente'
    assert 'id' in data

    # Verifica no banco
    db_valor = await session.scalar(
        select(DiariaValor).where(DiariaValor.id == data['id'])
    )
    assert db_valor is not None
    assert db_valor.valor == 320.00


async def test_create_diaria_valor_with_data_fim(
    client, session, token_sistema
):
    """Testa criacao de valor de diaria com data_fim."""
    today = date.today()
    valor_data = {
        'grupo_pg': 2,
        'grupo_cid': 1,
        'valor': 280.00,
        'data_inicio': today.isoformat(),
        'data_fim': (today + timedelta(days=365)).isoformat(),
    }

    response = await client.post(
        '/admin/diarias/valores/',
        headers={'Authorization': f'Bearer {token_sistema}'},
        json=valor_data,
    )

    assert response.status_code == HTTPStatus.CREATED
    resp = response.json()
    assert resp['status'] == 'success'
    data = resp['data']
    assert data['data_fim'] == (today + timedelta(days=365)).isoformat()


async def test_create_diaria_valor_future_start_date(client, token_sistema):
    """Testa criacao de valor com data_inicio futura (status proximo)."""
    future_date = date.today() + timedelta(days=30)
    valor_data = {
        'grupo_pg': 1,
        'grupo_cid': 1,
        'valor': 400.00,
        'data_inicio': future_date.isoformat(),
    }

    response = await client.post(
        '/admin/diarias/valores/',
        headers={'Authorization': f'Bearer {token_sistema}'},
        json=valor_data,
    )

    assert response.status_code == HTTPStatus.CREATED
    resp = response.json()
    assert resp['status'] == 'success'
    data = resp['data']
    assert data['status'] == 'proximo'


async def test_create_diaria_valor_data_fim_before_data_inicio(
    client, token_sistema
):
    """Testa que data_fim <= data_inicio falha."""
    today = date.today()
    valor_data = {
        'grupo_pg': 1,
        'grupo_cid': 1,
        'valor': 300.00,
        'data_inicio': today.isoformat(),
        'data_fim': (today - timedelta(days=1)).isoformat(),
    }

    response = await client.post(
        '/admin/diarias/valores/',
        headers={'Authorization': f'Bearer {token_sistema}'},
        json=valor_data,
    )

    assert response.status_code == HTTPStatus.BAD_REQUEST
    assert 'Data fim deve ser maior' in response.json()['message']


async def test_create_diaria_valor_data_fim_equal_data_inicio(
    client, token_sistema
):
    """Testa que data_fim == data_inicio falha."""
    today = date.today()
    valor_data = {
        'grupo_pg': 1,
        'grupo_cid': 1,
        'valor': 300.00,
        'data_inicio': today.isoformat(),
        'data_fim': today.isoformat(),
    }

    response = await client.post(
        '/admin/diarias/valores/',
        headers={'Authorization': f'Bearer {token_sistema}'},
        json=valor_data,
    )

    assert response.status_code == HTTPStatus.BAD_REQUEST
    assert 'Data fim deve ser maior' in response.json()['message']


async def test_create_diaria_valor_without_token(client):
    """Testa que requisicao sem token_sistema falha."""
    valor_data = {
        'grupo_pg': 1,
        'grupo_cid': 1,
        'valor': 300.00,
        'data_inicio': date.today().isoformat(),
    }

    response = await client.post('/admin/diarias/valores/', json=valor_data)

    assert response.status_code == HTTPStatus.UNAUTHORIZED


async def test_create_diaria_valor_missing_required_field(
    client, token_sistema
):
    """Testa que campo obrigatorio faltando falha."""
    # Falta o campo 'valor'
    valor_data = {
        'grupo_pg': 1,
        'grupo_cid': 1,
        'data_inicio': date.today().isoformat(),
    }

    response = await client.post(
        '/admin/diarias/valores/',
        headers={'Authorization': f'Bearer {token_sistema}'},
        json=valor_data,
    )

    assert response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY


async def test_create_diaria_valor_zero_fails(client, token_sistema):
    """Testa que valor zero falha (schema exige valor > 0)."""
    valor_data = {
        'grupo_pg': 1,
        'grupo_cid': 1,
        'valor': 0,
        'data_inicio': date.today().isoformat(),
    }

    response = await client.post(
        '/admin/diarias/valores/',
        headers={'Authorization': f'Bearer {token_sistema}'},
        json=valor_data,
    )

    assert response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY


async def test_create_diaria_valor_negative_fails(client, token_sistema):
    """Testa que valor negativo falha."""
    valor_data = {
        'grupo_pg': 1,
        'grupo_cid': 1,
        'valor': -50.00,
        'data_inicio': date.today().isoformat(),
    }

    response = await client.post(
        '/admin/diarias/valores/',
        headers={'Authorization': f'Bearer {token_sistema}'},
        json=valor_data,
    )

    assert response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY


async def test_create_diaria_valor_auto_close_previous(
    client, session, token_sistema
):
    """Testa que criar novo valor fecha o anterior."""
    today = date.today()

    # grupo_cid=4 nao existe no seed (seed usa 1,2,3)
    valor_anterior = DiariaValorFactory(
        grupo_pg=1,
        grupo_cid=4,
        valor=300.00,
        data_inicio=today - timedelta(days=60),
        data_fim=None,
    )
    session.add(valor_anterior)
    await session.commit()
    await session.refresh(valor_anterior)

    novo_data = {
        'grupo_pg': 1,
        'grupo_cid': 4,
        'valor': 350.00,
        'data_inicio': today.isoformat(),
    }

    response = await client.post(
        '/admin/diarias/valores/',
        headers={'Authorization': f'Bearer {token_sistema}'},
        json=novo_data,
    )

    assert response.status_code == HTTPStatus.CREATED

    await session.refresh(valor_anterior)
    assert valor_anterior.data_fim == today - timedelta(days=1)


async def test_create_diaria_valor_auto_close_validation_error(
    client, session, token_sistema
):
    """Testa erro quando novo valor comeca antes do vigente."""
    today = date.today()

    valor_anterior = DiariaValorFactory(
        grupo_pg=1,
        grupo_cid=4,
        valor=300.00,
        data_inicio=today,
        data_fim=None,
    )
    session.add(valor_anterior)
    await session.commit()

    novo_data = {
        'grupo_pg': 1,
        'grupo_cid': 4,
        'valor': 350.00,
        'data_inicio': (today - timedelta(days=5)).isoformat(),
    }

    response = await client.post(
        '/admin/diarias/valores/',
        headers={'Authorization': f'Bearer {token_sistema}'},
        json=novo_data,
    )

    assert response.status_code == HTTPStatus.BAD_REQUEST
    msg = response.json()['message']
    assert 'precisa começar pelo menos dois dias depois' in msg
    assert f'({today.strftime("%d/%m/%Y")})' in msg


async def test_create_diaria_valor_sobreposicao_banda_fechada_conflito(
    client, session, token_sistema
):
    """Criar faixa que sobrepoe uma banda fechada da mesma chave -> 409.

    Usa grupo_cid=4 (sem seed, logo sem periodo aberto e sem auto-close).
    Insere uma banda fechada e tenta criar uma faixa que cai dentro dela.
    """
    fechado = DiariaValorFactory(
        grupo_pg=1,
        grupo_cid=4,
        valor=300.00,
        data_inicio=date(2025, 1, 1),
        data_fim=date(2025, 12, 31),
    )
    session.add(fechado)
    await session.commit()

    novo_data = {
        'grupo_pg': 1,
        'grupo_cid': 4,
        'valor': 320.00,
        'data_inicio': '2025-06-01',
        'data_fim': '2025-09-30',
    }

    response = await client.post(
        '/admin/diarias/valores/',
        headers={'Authorization': f'Bearer {token_sistema}'},
        json=novo_data,
    )

    assert response.status_code == HTTPStatus.CONFLICT
    assert 'sobrep' in response.json()['message'].lower()


async def test_create_diaria_valor_no_auto_close_different_group(
    client, session, token_sistema
):
    """Testa que auto-close nao afeta grupos diferentes."""
    today = date.today()

    # grupo_cid=4 nao existe no seed
    valor_existente = DiariaValorFactory(
        grupo_pg=1,
        grupo_cid=4,
        valor=300.00,
        data_inicio=today - timedelta(days=60),
        data_fim=None,
    )
    session.add(valor_existente)
    await session.commit()
    await session.refresh(valor_existente)

    # grupo_pg diferente (2 vs 1), mesmo grupo_cid=4
    novo_data = {
        'grupo_pg': 2,
        'grupo_cid': 4,
        'valor': 400.00,
        'data_inicio': today.isoformat(),
    }

    response = await client.post(
        '/admin/diarias/valores/',
        headers={'Authorization': f'Bearer {token_sistema}'},
        json=novo_data,
    )

    assert response.status_code == HTTPStatus.CREATED

    await session.refresh(valor_existente)
    assert valor_existente.data_fim is None


async def test_create_diaria_valor_um_dia_depois_do_inicio_vigente_400(
    client, session, token_sistema
):
    """Começar no dia seguinte ao início da vigência aberta deixaria a
    anterior com `data_fim == data_inicio` (viola a restrição da tabela):
    é 400, não 500."""
    aberta = await session.scalar(
        select(DiariaValor).where(
            DiariaValor.grupo_pg == 4,
            DiariaValor.grupo_cid == 3,
            DiariaValor.data_fim.is_(None),
        )
    )
    assert aberta is not None
    inicio = aberta.data_inicio

    response = await client.post(
        '/admin/diarias/valores/',
        headers={'Authorization': f'Bearer {token_sistema}'},
        json={
            'grupo_pg': 4,
            'grupo_cid': 3,
            'valor': 310,
            'data_inicio': (inicio + timedelta(days=1)).isoformat(),
        },
    )

    assert response.status_code == HTTPStatus.BAD_REQUEST
    msg = response.json()['message']
    assert 'precisa começar pelo menos dois dias depois' in msg
    assert f'({inicio.strftime("%d/%m/%Y")})' in msg
