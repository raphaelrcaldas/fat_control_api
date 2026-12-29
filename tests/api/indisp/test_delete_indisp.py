"""
Testes para o endpoint DELETE /indisp/{id}.

Este endpoint realiza soft delete de uma indisponibilidade.
Requer autenticação.
"""

from http import HTTPStatus

import pytest
from sqlalchemy.future import select

from fcontrol_api.models.security.logs import UserActionLog
from fcontrol_api.models.shared.indisp import Indisp
from fcontrol_api.models.shared.notificacao import Notificacao

pytestmark = pytest.mark.anyio


async def test_delete_indisp_success(client, session, indisp, token):
    """Testa soft delete de indisponibilidade com sucesso."""
    response = await client.delete(
        f'/indisp/{indisp.id}',
        headers={'Authorization': f'Bearer {token}'},
    )

    assert response.status_code == HTTPStatus.OK
    resp = response.json()
    assert resp['status'] == 'success'
    assert resp['message'] == 'Indisponibilidade deletada'


async def test_delete_indisp_sets_deleted_at(client, session, indisp, token):
    """Testa que deleted_at é setado após deleção."""
    assert indisp.deleted_at is None

    response = await client.delete(
        f'/indisp/{indisp.id}',
        headers={'Authorization': f'Bearer {token}'},
    )

    assert response.status_code == HTTPStatus.OK

    # Recarrega do banco
    await session.refresh(indisp)
    assert indisp.deleted_at is not None


async def test_delete_indisp_not_found(client, token):
    """Testa que ID não existente retorna 404."""
    response = await client.delete(
        '/indisp/99999',
        headers={'Authorization': f'Bearer {token}'},
    )

    assert response.status_code == HTTPStatus.NOT_FOUND
    resp = response.json()
    assert resp['status'] == 'error'
    assert 'não encontrada' in resp['message']


async def test_delete_indisp_without_token_fails(client, indisp):
    """Testa que requisição sem token falha."""
    response = await client.delete(f'/indisp/{indisp.id}')

    assert response.status_code == HTTPStatus.UNAUTHORIZED


async def test_delete_indisp_already_deleted(client, session, indisp, token):
    """A segunda exclusão é recusada, sem novo log, aviso ou data."""
    headers = {'Authorization': f'Bearer {token}'}
    response = await client.delete(f'/indisp/{indisp.id}', headers=headers)
    assert response.status_code == HTTPStatus.OK
    await session.refresh(indisp)
    deleted_at = indisp.deleted_at

    response = await client.delete(f'/indisp/{indisp.id}', headers=headers)
    assert response.status_code == HTTPStatus.BAD_REQUEST
    assert response.json()['message'] == 'Indisponibilidade já excluída'

    await session.refresh(indisp)
    assert indisp.deleted_at == deleted_at
    logs = await session.scalars(
        select(UserActionLog).where(
            UserActionLog.resource == 'ops.indisp',
            UserActionLog.resource_id == indisp.id,
        )
    )
    assert len(logs.all()) == 1
    avisos = await session.scalars(
        select(Notificacao).where(
            Notificacao.recurso == 'ops.indisp',
            Notificacao.recurso_id == indisp.id,
        )
    )
    assert len(avisos.all()) == 1


async def test_delete_indisp_record_persists_in_db(
    client, session, indisp, token
):
    """Testa que registro persiste no banco após soft delete."""
    indisp_id = indisp.id

    response = await client.delete(
        f'/indisp/{indisp_id}',
        headers={'Authorization': f'Bearer {token}'},
    )

    assert response.status_code == HTTPStatus.OK

    # Verifica que ainda existe no banco
    db_indisp = await session.scalar(
        select(Indisp).where(Indisp.id == indisp_id)
    )
    assert db_indisp is not None
    assert db_indisp.deleted_at is not None
