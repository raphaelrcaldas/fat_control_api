"""Acúmulo de perfis por organização (`/security/roles/users/{user_id}`).

Um usuário pode ter vários vínculos na mesma org; o PUT grava o conjunto
final e audita um evento por perfil.

Seeds de role: 1=admin, 2=user, 3=viewer. Tenants: '11gt' e '1gt'.
"""

import asyncio
import json
from http import HTTPStatus

import pytest
from fastapi import HTTPException
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.future import select

from fcontrol_api.models.security.logs import UserActionLog
from fcontrol_api.models.security.resources import UserRole
from fcontrol_api.models.shared.users import User
from fcontrol_api.routers.security.roles import set_user_roles
from fcontrol_api.schemas.security.security import UserRolesUpdate
from fcontrol_api.security import AdminScope
from tests.concorrencia import aguardar_lock, encerrar, pid
from tests.factories import UserFactory

pytestmark = pytest.mark.anyio

ADMIN, USER, VIEWER = 1, 2, 3


async def _bind(session, user_id, role_id, org):
    session.add(UserRole(user_id=user_id, role_id=role_id, organizacao_id=org))
    await session.commit()


async def _role_ids(session, user_id, org):
    result = await session.scalars(
        select(UserRole.role_id)
        .where(
            UserRole.user_id == user_id,
            UserRole.organizacao_id.is_not_distinct_from(org),
        )
        .order_by(UserRole.role_id)
    )
    return list(result.all())


async def _logs(session, resource_id):
    result = await session.scalars(
        select(UserActionLog)
        .where(
            UserActionLog.resource == 'users',
            UserActionLog.resource_id == resource_id,
        )
        .order_by(UserActionLog.id)
    )
    return [
        (
            log.action,
            json.loads(log.before) if log.before else None,
            json.loads(log.after),
        )
        for log in result.all()
    ]


async def _put(client, token, user_id, novos, atuais, org='11gt'):
    return await client.put(
        f'/security/roles/users/{user_id}',
        json={
            'organizacao_id': org,
            'role_ids': novos,
            'role_ids_atuais': atuais,
        },
        headers={'Authorization': f'Bearer {token}'},
    )


# --- PUT: gravação -------------------------------------------------------- #


async def test_put_substitui_o_conjunto_e_audita_por_perfil(
    client, session, users, unit_admin_token
):
    user, other = users
    await _bind(session, other.id, USER, '11gt')

    response = await _put(
        client, unit_admin_token, other.id, [VIEWER, ADMIN], [USER]
    )

    assert response.status_code == HTTPStatus.OK
    assert await _role_ids(session, other.id, '11gt') == [ADMIN, VIEWER]
    # Remoções antes das adições, cada grupo em ordem de nome.
    assert await _logs(session, other.id) == [
        (
            'role-delete',
            {'role': 'user', 'organizacao': '11gt'},
            {'role': '', 'organizacao': '11gt'},
        ),
        ('role-add', None, {'role': 'admin', 'organizacao': '11gt'}),
        ('role-add', None, {'role': 'viewer', 'organizacao': '11gt'}),
    ]
    autores = await session.scalars(
        select(UserActionLog.user_id).where(
            UserActionLog.resource_id == other.id
        )
    )
    assert set(autores.all()) == {user.id}


async def test_put_ids_repetidos_contam_uma_vez(
    client, session, users, unit_admin_token
):
    _, other = users

    response = await _put(client, unit_admin_token, other.id, [USER, USER], [])

    assert response.status_code == HTTPStatus.OK
    assert await _role_ids(session, other.id, '11gt') == [USER]
    assert len(await _logs(session, other.id)) == 1


async def test_put_vazio_remove_todo_o_acesso_so_daquela_org(
    client, session, users, unit_admin_token
):
    _, other = users
    await _bind(session, other.id, USER, '11gt')
    await _bind(session, other.id, VIEWER, '11gt')
    await _bind(session, other.id, VIEWER, '1gt')

    response = await _put(
        client, unit_admin_token, other.id, [], [USER, VIEWER]
    )

    assert response.status_code == HTTPStatus.OK
    assert await _role_ids(session, other.id, '11gt') == []
    assert await _role_ids(session, other.id, '1gt') == [VIEWER]
    assert [log[0] for log in await _logs(session, other.id)] == [
        'role-delete',
        'role-delete',
    ]


async def test_put_conjunto_igual_nao_audita(
    client, session, users, unit_admin_token
):
    _, other = users
    await _bind(session, other.id, USER, '11gt')
    await _bind(session, other.id, VIEWER, '11gt')

    response = await _put(
        client, unit_admin_token, other.id, [VIEWER, USER], [USER, VIEWER]
    )

    assert response.status_code == HTTPStatus.OK
    assert await _role_ids(session, other.id, '11gt') == [USER, VIEWER]
    assert await _logs(session, other.id) == []


# --- PUT: recusas --------------------------------------------------------- #


@pytest.mark.parametrize('atuais', [[], [VIEWER], [USER, VIEWER]])
async def test_put_tela_desatualizada_409_sem_gravar(
    client, session, users, unit_admin_token, atuais
):
    _, other = users
    await _bind(session, other.id, USER, '11gt')

    response = await _put(client, unit_admin_token, other.id, [ADMIN], atuais)

    assert response.status_code == HTTPStatus.CONFLICT
    assert await _role_ids(session, other.id, '11gt') == [USER]
    assert await _logs(session, other.id) == []


async def test_put_perfil_inexistente_404_sem_gravar(
    client, session, users, unit_admin_token
):
    _, other = users
    await _bind(session, other.id, USER, '11gt')

    response = await _put(
        client, unit_admin_token, other.id, [VIEWER, 999999], [USER]
    )

    assert response.status_code == HTTPStatus.NOT_FOUND
    assert response.json()['message'] == 'Perfil não encontrado'
    assert await _role_ids(session, other.id, '11gt') == [USER]
    assert await _logs(session, other.id) == []


async def test_put_usuario_inexistente_404(client, unit_admin_token):
    response = await _put(client, unit_admin_token, 999999, [USER], [])

    assert response.status_code == HTTPStatus.NOT_FOUND
    assert response.json()['message'] == 'Usuário não encontrado'


async def test_put_org_sem_tenant_404(client, users, sysadmin_token):
    _, other = users

    response = await _put(
        client, sysadmin_token, other.id, [USER], [], org='zztest'
    )

    assert response.status_code == HTTPStatus.NOT_FOUND


@pytest.mark.parametrize('org', ['1gt', None])
async def test_admin_de_unidade_nao_grava_fora_da_propria_org(
    client, session, users, unit_admin_token, org
):
    _, other = users

    response = await _put(
        client, unit_admin_token, other.id, [ADMIN], [], org=org
    )

    assert response.status_code == HTTPStatus.FORBIDDEN
    assert await _role_ids(session, other.id, org) == []
    assert await _logs(session, other.id) == []


async def test_put_sistema_so_aceita_admin(
    client, session, users, sysadmin_token
):
    _, other = users

    recusado = await _put(
        client, sysadmin_token, other.id, [ADMIN, USER], [], org=None
    )
    assert recusado.status_code == HTTPStatus.UNPROCESSABLE_ENTITY
    assert await _role_ids(session, other.id, None) == []
    assert await _logs(session, other.id) == []

    aceito = await _put(
        client, sysadmin_token, other.id, [ADMIN], [], org=None
    )
    assert aceito.status_code == HTTPStatus.OK
    assert await _role_ids(session, other.id, None) == [ADMIN]


async def test_put_proprio_usuario_403(
    client, session, users, unit_admin_token
):
    user, _ = users

    response = await _put(
        client, unit_admin_token, user.id, [ADMIN, USER], [ADMIN]
    )

    assert response.status_code == HTTPStatus.FORBIDDEN
    assert response.json()['message'] == (
        'Você não pode alterar o próprio perfil'
    )
    assert await _role_ids(session, user.id, '11gt') == [ADMIN]


@pytest.mark.parametrize('org', ['11gt', None])
async def test_put_admin_removido_durante_a_requisicao_nao_se_regrava(
    session, users, org
):
    """O gate já passou, mas outro admin retirou o vínculo antes da trava."""
    user, _ = users

    with pytest.raises(HTTPException) as erro:
        await set_user_roles(
            user.id,
            UserRolesUpdate(
                organizacao_id=org, role_ids=[ADMIN], role_ids_atuais=[]
            ),
            session,
            AdminScope(user, org),
        )

    assert erro.value.status_code == HTTPStatus.FORBIDDEN
    assert await _role_ids(session, user.id, org) == []


async def test_put_simultaneo_espera_a_trava_e_responde_409(session, users):
    """A segunda gravação só compara depois que a primeira confirma."""
    admin, _ = users
    engine = session.bind.engine
    async with AsyncSession(engine, expire_on_commit=False) as setup:
        alvo = UserFactory()
        setup.add(alvo)
        await setup.commit()

    try:
        async with (
            AsyncSession(engine) as a,
            AsyncSession(engine) as b,
            AsyncSession(engine) as observer,
        ):
            await a.scalar(
                select(User.id)
                .where(User.id == alvo.id)
                .with_for_update(key_share=True)
            )
            a.add(
                UserRole(user_id=alvo.id, role_id=USER, organizacao_id='11gt')
            )
            await a.flush()
            holder, waiter = await pid(a), await pid(b)
            tarefa = asyncio.create_task(
                set_user_roles(
                    alvo.id,
                    UserRolesUpdate(
                        organizacao_id='11gt',
                        role_ids=[VIEWER],
                        role_ids_atuais=[],
                    ),
                    b,
                    AdminScope(admin, '11gt'),
                )
            )
            try:
                esperou = await aguardar_lock(
                    observer, tarefa, pid=waiter, bloqueador=holder
                )
                await a.commit()
                assert esperou
                with pytest.raises(HTTPException) as erro:
                    await tarefa
            finally:
                await encerrar([tarefa])

        assert erro.value.status_code == HTTPStatus.CONFLICT
        assert await _role_ids(session, alvo.id, '11gt') == [USER]
    finally:
        async with AsyncSession(engine) as limpeza:
            await limpeza.execute(
                delete(UserRole).where(UserRole.user_id == alvo.id)
            )
            await limpeza.execute(delete(User).where(User.id == alvo.id))
            await limpeza.commit()


async def test_put_admin_de_sistema_se_da_acesso_a_unidade_uma_vez(
    client, session, users, sysadmin_token
):
    user, _ = users

    primeiro = await _put(
        client, sysadmin_token, user.id, [ADMIN, USER], [], org='1gt'
    )
    assert primeiro.status_code == HTTPStatus.OK
    assert await _role_ids(session, user.id, '1gt') == [ADMIN, USER]

    segundo = await _put(
        client, sysadmin_token, user.id, [], [ADMIN, USER], org='1gt'
    )
    assert segundo.status_code == HTTPStatus.FORBIDDEN
    assert await _role_ids(session, user.id, '1gt') == [ADMIN, USER]


async def test_put_exige_admin(client, session, users, nonadmin_token):
    _, other = users

    response = await _put(client, nonadmin_token, other.id, [ADMIN], [USER])

    assert response.status_code == HTTPStatus.FORBIDDEN
    assert await _role_ids(session, other.id, '11gt') == [USER]


# --- GET de um usuário ---------------------------------------------------- #


async def _get(client, token, user_id, org):
    return await client.get(
        f'/security/roles/users/{user_id}',
        params={'organizacao_id': org} if org else {},
        headers={'Authorization': f'Bearer {token}'},
    )


async def test_get_perfis_do_usuario_so_da_org_pedida(
    client, session, users, unit_admin_token
):
    _, other = users
    await _bind(session, other.id, VIEWER, '11gt')
    await _bind(session, other.id, USER, '11gt')
    await _bind(session, other.id, ADMIN, '1gt')

    response = await _get(client, unit_admin_token, other.id, '11gt')

    assert response.status_code == HTTPStatus.OK
    assert [(r['id'], r['name']) for r in response.json()['data']] == [
        (USER, 'user'),
        (VIEWER, 'viewer'),
    ]


@pytest.mark.parametrize('org', ['1gt', None])
async def test_get_admin_de_unidade_nao_le_outra_org(
    client, session, users, unit_admin_token, org
):
    _, other = users

    response = await _get(client, unit_admin_token, other.id, org)

    assert response.status_code == HTTPStatus.FORBIDDEN


async def test_get_admin_de_sistema_le_qualquer_org(
    client, session, users, sysadmin_token
):
    _, other = users
    await _bind(session, other.id, VIEWER, '1gt')

    unidade = await _get(client, sysadmin_token, other.id, '1gt')
    sistema = await _get(client, sysadmin_token, other.id, None)

    assert [r['name'] for r in unidade.json()['data']] == ['viewer']
    assert sistema.status_code == HTTPStatus.OK
    assert sistema.json()['data'] == []


# --- Rotas antigas com quem acumula --------------------------------------- #


async def test_put_antigo_recusa_quem_acumula(
    client, session, users, unit_admin_token
):
    _, other = users
    await _bind(session, other.id, USER, '11gt')
    await _bind(session, other.id, VIEWER, '11gt')

    response = await client.put(
        '/security/roles/users/',
        json={'user_id': other.id, 'role_id': 1, 'organizacao_id': '11gt'},
        headers={'Authorization': f'Bearer {unit_admin_token}'},
    )

    assert response.status_code == HTTPStatus.CONFLICT
    assert await _role_ids(session, other.id, '11gt') == [USER, VIEWER]
    assert await _logs(session, other.id) == []


async def test_delete_antigo_retira_so_o_perfil_informado(
    client, session, users, unit_admin_token
):
    _, other = users
    await _bind(session, other.id, USER, '11gt')
    await _bind(session, other.id, VIEWER, '11gt')

    response = await client.request(
        'DELETE',
        '/security/roles/users/',
        json={
            'user_id': other.id,
            'role_id': VIEWER,
            'organizacao_id': '11gt',
        },
        headers={'Authorization': f'Bearer {unit_admin_token}'},
    )

    assert response.status_code == HTTPStatus.OK
    assert await _role_ids(session, other.id, '11gt') == [USER]
