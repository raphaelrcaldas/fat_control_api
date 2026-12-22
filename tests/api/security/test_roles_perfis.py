"""Criação, edição e exclusão de perfis (`/security/roles`).

O catálogo é global, então as três rotas são do admin de sistema. Nome único
sem diferenciar maiúsculas, `admin` intocável e exclusão recusada enquanto
houver militar vinculado em qualquer organização.

Seeds de role: 1=admin, 2=user, 3=viewer. Tenants: '11gt' e '1gt'.
"""

import asyncio
import json
from http import HTTPStatus

import pytest
from fastapi import HTTPException
from sqlalchemy import delete, func
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.future import select

from fcontrol_api.models.security.logs import UserActionLog
from fcontrol_api.models.security.resources import (
    Permissions,
    Resources,
    RolePermissions,
    Roles,
    UserRole,
)
from fcontrol_api.models.shared.users import User
from fcontrol_api.routers.security.roles import delete_role, set_user_roles
from fcontrol_api.schemas.security.security import UserRolesUpdate
from fcontrol_api.security import AdminScope
from tests.concorrencia import aguardar_lock, encerrar, pid
from tests.factories import UserFactory

pytestmark = pytest.mark.anyio

ADMIN, USER = 1, 2
BASE = '/security/roles/'


def _auth(token):
    return {'Authorization': f'Bearer {token}'}


def _body(name='Chefe da Escala', description='Escala', permission_ids=()):
    return {
        'name': name,
        'description': description,
        'permission_ids': list(permission_ids),
    }


async def _criar(client, token, **campos):
    return await client.post(BASE, json=_body(**campos), headers=_auth(token))


async def _editar(client, token, role_id, atuais=(), **campos):
    return await client.put(
        f'{BASE}{role_id}',
        json={**_body(**campos), 'permission_ids_atuais': list(atuais)},
        headers=_auth(token),
    )


async def _excluir(client, token, role_id):
    return await client.delete(f'{BASE}{role_id}', headers=_auth(token))


async def _permissoes(session, resource='ops.aeronaves', actions=('view',)):
    recurso = Resources(name=resource, description='desc')
    session.add(recurso)
    await session.flush()
    perms = [
        Permissions(resource_id=recurso.id, name=action, description='desc')
        for action in actions
    ]
    session.add_all(perms)
    await session.commit()
    return [p.id for p in perms]


async def _perfil(session, role_id):
    """(nome, descrição) gravados, sem passar pelo identity map."""
    result = await session.execute(
        select(Roles.name, Roles.description).where(Roles.id == role_id)
    )
    row = result.one_or_none()
    return tuple(row) if row else None


async def _grants(session, role_id):
    result = await session.scalars(
        select(RolePermissions.permission_id).where(
            RolePermissions.role_id == role_id
        )
    )
    return sorted(result.all())


async def _total_perfis(session):
    return await session.scalar(select(func.count(Roles.id)))


async def _logs(session):
    result = await session.scalars(
        select(UserActionLog)
        .where(UserActionLog.resource == 'roles')
        .order_by(UserActionLog.id)
    )
    return [
        (
            log.action,
            log.resource_id,
            json.loads(log.before) if log.before else None,
            json.loads(log.after) if log.after else None,
        )
        for log in result.all()
    ]


# --- Gates ---------------------------------------------------------------- #


@pytest.mark.parametrize('perfil', ['admin_de_unidade', 'nao_admin'])
@pytest.mark.parametrize(
    ('metodo', 'url'),
    [('POST', BASE), ('PUT', f'{BASE}{USER}'), ('DELETE', f'{BASE}{USER}')],
)
async def test_gates_exigem_admin_de_sistema(
    client,
    session,
    unit_admin_token,
    nonadmin_token,
    perfil,
    metodo,
    url,
):
    token = {
        'admin_de_unidade': unit_admin_token,
        'nao_admin': nonadmin_token,
    }[perfil]
    antes = await _perfil(session, USER)
    total = await _total_perfis(session)

    response = await client.request(
        metodo, url, json=_body(), headers=_auth(token)
    )

    assert response.status_code == HTTPStatus.FORBIDDEN
    assert response.json()['message'] == 'SCOPE_FORBIDDEN'
    assert await _perfil(session, USER) == antes
    assert await _total_perfis(session) == total


# --- Criação -------------------------------------------------------------- #


async def test_criar_grava_perfil_permissoes_e_auditoria(
    client, session, users, sysadmin_token
):
    user, _ = users
    view, create = await _permissoes(session, actions=('view', 'create'))

    response = await _criar(
        client,
        sysadmin_token,
        name='  Chefe da Escala  ',
        permission_ids=[view, create, view],
    )

    assert response.status_code == HTTPStatus.CREATED
    role_id = response.json()['data']
    assert await _perfil(session, role_id) == ('Chefe da Escala', 'Escala')
    assert await _grants(session, role_id) == sorted([view, create])
    assert await _logs(session) == [
        (
            'create',
            role_id,
            None,
            {
                'name': 'Chefe da Escala',
                'description': 'Escala',
                'permissions': 'ops.aeronaves.create, ops.aeronaves.view',
            },
        )
    ]
    autor = await session.scalar(
        select(UserActionLog.user_id).where(UserActionLog.resource == 'roles')
    )
    assert autor == user.id


async def test_criar_aceita_lista_de_permissoes_vazia(
    client, session, sysadmin_token
):
    response = await _criar(client, sysadmin_token)

    assert response.status_code == HTTPStatus.CREATED
    assert await _grants(session, response.json()['data']) == []


async def test_criar_aceita_nome_com_50_caracteres(client, sysadmin_token):
    response = await _criar(client, sysadmin_token, name=f' {"a" * 50} ')

    assert response.status_code == HTTPStatus.CREATED


@pytest.mark.parametrize('name', ['', '   ', 'a' * 51, 'Escala, Chefe'])
async def test_nome_invalido_422(client, session, sysadmin_token, name):
    total = await _total_perfis(session)

    criacao = await _criar(client, sysadmin_token, name=name)
    edicao = await _editar(client, sysadmin_token, USER, name=name)

    assert criacao.status_code == HTTPStatus.UNPROCESSABLE_ENTITY
    assert edicao.status_code == HTTPStatus.UNPROCESSABLE_ENTITY
    assert await _total_perfis(session) == total


@pytest.mark.parametrize('name', ['Admin', 'ADMIN', 'Viewer', ' user '])
async def test_criar_nome_repetido_409(client, session, sysadmin_token, name):
    total = await _total_perfis(session)

    response = await _criar(client, sysadmin_token, name=name)

    assert response.status_code == HTTPStatus.CONFLICT
    assert response.json()['message'] == 'Já existe um perfil com esse nome'
    assert await _total_perfis(session) == total
    assert await _logs(session) == []


async def test_criar_permissao_inexistente_404_sem_gravar(
    client, session, sysadmin_token
):
    (view,) = await _permissoes(session)
    total = await _total_perfis(session)

    response = await _criar(
        client, sysadmin_token, permission_ids=[view, 999999]
    )

    assert response.status_code == HTTPStatus.NOT_FOUND
    assert response.json()['message'] == 'Permissão não encontrada'
    assert await _total_perfis(session) == total
    assert await _logs(session) == []


# --- Edição --------------------------------------------------------------- #


async def test_editar_substitui_tudo_e_audita(client, session, sysadmin_token):
    view, create, update = await _permissoes(
        session, actions=('view', 'create', 'update')
    )
    criado = await _criar(
        client, sysadmin_token, permission_ids=[view, create]
    )
    role_id = criado.json()['data']

    response = await _editar(
        client,
        sysadmin_token,
        role_id,
        atuais=[view, create],
        name='Escalante',
        description='Nova',
        permission_ids=[create, update, update],
    )

    assert response.status_code == HTTPStatus.OK
    assert await _perfil(session, role_id) == ('Escalante', 'Nova')
    assert await _grants(session, role_id) == sorted([create, update])
    assert (await _logs(session))[-1] == (
        'update',
        role_id,
        {
            'name': 'Chefe da Escala',
            'description': 'Escala',
            'permissions': 'ops.aeronaves.create, ops.aeronaves.view',
        },
        {
            'name': 'Escalante',
            'description': 'Nova',
            'permissions': 'ops.aeronaves.create, ops.aeronaves.update',
        },
    )


@pytest.mark.parametrize('name', ['Chefe da Escala', 'CHEFE DA ESCALA'])
async def test_editar_mantendo_o_proprio_nome(
    client, session, sysadmin_token, name
):
    criado = await _criar(client, sysadmin_token)
    role_id = criado.json()['data']

    response = await _editar(
        client, sysadmin_token, role_id, name=name, description='Outra'
    )

    assert response.status_code == HTTPStatus.OK
    assert await _perfil(session, role_id) == (name, 'Outra')


async def test_editar_so_permissoes_e_esvaziar(
    client, session, sysadmin_token
):
    (view,) = await _permissoes(session)
    criado = await _criar(client, sysadmin_token, permission_ids=[view])
    role_id = criado.json()['data']

    response = await _editar(client, sysadmin_token, role_id, atuais=[view])

    assert response.status_code == HTTPStatus.OK
    assert await _grants(session, role_id) == []
    assert [log[0] for log in await _logs(session)] == ['create', 'update']


async def test_editar_sem_mudanca_nao_audita(client, session, sysadmin_token):
    (view,) = await _permissoes(session)
    criado = await _criar(client, sysadmin_token, permission_ids=[view])
    role_id = criado.json()['data']

    response = await _editar(
        client,
        sysadmin_token,
        role_id,
        atuais=[view],
        name=' Chefe da Escala ',
        permission_ids=[view, view],
    )

    assert response.status_code == HTTPStatus.OK
    assert await _grants(session, role_id) == [view]
    assert [log[0] for log in await _logs(session)] == ['create']


@pytest.mark.parametrize('name', ['Admin', 'VIEWER'])
async def test_renomear_para_nome_existente_409_sem_gravar(
    client, session, sysadmin_token, name
):
    (view,) = await _permissoes(session)
    criado = await _criar(client, sysadmin_token)
    role_id = criado.json()['data']

    response = await _editar(
        client,
        sysadmin_token,
        role_id,
        name=name,
        permission_ids=[view],
    )

    assert response.status_code == HTTPStatus.CONFLICT
    assert await _perfil(session, role_id) == ('Chefe da Escala', 'Escala')
    assert await _grants(session, role_id) == []
    assert [log[0] for log in await _logs(session)] == ['create']


async def test_editar_permissao_inexistente_404_sem_gravar(
    client, session, sysadmin_token
):
    (view,) = await _permissoes(session)
    criado = await _criar(client, sysadmin_token, permission_ids=[view])
    role_id = criado.json()['data']

    response = await _editar(
        client,
        sysadmin_token,
        role_id,
        atuais=[view],
        name='Outro',
        permission_ids=[999999],
    )

    assert response.status_code == HTTPStatus.NOT_FOUND
    assert await _perfil(session, role_id) == ('Chefe da Escala', 'Escala')
    assert await _grants(session, role_id) == [view]


async def test_editar_com_tela_velha_409_nao_devolve_permissao(
    client, session, sysadmin_token
):
    view, delete = await _permissoes(session, actions=('view', 'delete'))
    criado = await _criar(
        client, sysadmin_token, permission_ids=[view, delete]
    )
    role_id = criado.json()['data']
    retirada = await _editar(
        client,
        sysadmin_token,
        role_id,
        atuais=[view, delete],
        permission_ids=[view],
    )
    assert retirada.status_code == HTTPStatus.OK

    # Outra pessoa, com a tela de antes, só corrige a descrição.
    response = await _editar(
        client,
        sysadmin_token,
        role_id,
        atuais=[view, delete],
        description='Corrigida',
        permission_ids=[view, delete],
    )

    assert response.status_code == HTTPStatus.CONFLICT
    assert await _perfil(session, role_id) == ('Chefe da Escala', 'Escala')
    assert await _grants(session, role_id) == [view]
    assert [log[0] for log in await _logs(session)] == ['create', 'update']


@pytest.mark.parametrize('metodo', ['PUT', 'DELETE'])
async def test_perfil_admin_intocavel_403(
    client, session, sysadmin_token, metodo
):
    antes = await _perfil(session, ADMIN)

    response = await client.request(
        metodo,
        f'{BASE}{ADMIN}',
        json={**_body(), 'permission_ids_atuais': []},
        headers=_auth(sysadmin_token),
    )

    assert response.status_code == HTTPStatus.FORBIDDEN
    assert response.json()['message'] == (
        'O perfil de administrador não pode ser alterado'
    )
    assert await _perfil(session, ADMIN) == antes
    assert await _logs(session) == []


@pytest.mark.parametrize('metodo', ['PUT', 'DELETE'])
async def test_perfil_inexistente_404(client, sysadmin_token, metodo):
    response = await client.request(
        metodo,
        f'{BASE}999999',
        json={**_body(), 'permission_ids_atuais': []},
        headers=_auth(sysadmin_token),
    )

    assert response.status_code == HTTPStatus.NOT_FOUND
    assert response.json()['message'] == 'Perfil não encontrado'


# --- Exclusão ------------------------------------------------------------- #


async def test_excluir_remove_permissoes_e_audita(
    client, session, sysadmin_token
):
    (view,) = await _permissoes(session)
    criado = await _criar(client, sysadmin_token, permission_ids=[view])
    role_id = criado.json()['data']

    response = await _excluir(client, sysadmin_token, role_id)

    assert response.status_code == HTTPStatus.OK
    assert await _perfil(session, role_id) is None
    assert await _grants(session, role_id) == []
    # A permissão em si continua no catálogo.
    assert await session.get(Permissions, view) is not None
    assert (await _logs(session))[-1] == (
        'delete',
        role_id,
        {
            'name': 'Chefe da Escala',
            'description': 'Escala',
            'permissions': 'ops.aeronaves.view',
        },
        {'name': '', 'description': '', 'permissions': ''},
    )


@pytest.mark.parametrize('org', ['11gt', '1gt', None])
async def test_excluir_em_uso_409_em_qualquer_organizacao(
    client, session, users, sysadmin_token, org
):
    _, other = users
    (view,) = await _permissoes(session)
    criado = await _criar(client, sysadmin_token, permission_ids=[view])
    role_id = criado.json()['data']
    session.add(
        UserRole(user_id=other.id, role_id=role_id, organizacao_id=org)
    )
    await session.commit()

    response = await _excluir(client, sysadmin_token, role_id)

    assert response.status_code == HTTPStatus.CONFLICT
    assert response.json()['message'].startswith(
        'Perfil em uso por 1 militar(es).'
    )
    assert await _perfil(session, role_id) is not None
    assert await _grants(session, role_id) == [view]
    assert [log[0] for log in await _logs(session)] == ['create']


async def test_excluir_em_uso_conta_militares_distintos(
    client, session, users, sysadmin_token
):
    user, other = users
    criado = await _criar(client, sysadmin_token)
    role_id = criado.json()['data']
    session.add_all([
        UserRole(user_id=user_id, role_id=role_id, organizacao_id=org)
        for user_id, org in (
            (user.id, '1gt'),
            (other.id, '11gt'),
            (other.id, '1gt'),
        )
    ])
    await session.commit()

    response = await _excluir(client, sysadmin_token, role_id)

    assert response.status_code == HTTPStatus.CONFLICT
    assert 'em uso por 2 militar(es)' in response.json()['message']


# --- Efeito no acesso ----------------------------------------------------- #


async def test_perfil_criado_concede_e_deixa_de_conceder_acesso(
    client, session, users, sysadmin_token, nonadmin_token
):
    _, other = users
    (view,) = await _permissoes(session)
    url = '/estatistica/horas-anv/?ano_ref=2026'
    negado = await client.get(url, headers=_auth(nonadmin_token))
    assert negado.status_code == HTTPStatus.FORBIDDEN

    criado = await _criar(client, sysadmin_token, permission_ids=[view])
    role_id = criado.json()['data']
    atribuido = await client.put(
        f'{BASE}users/{other.id}',
        json={
            'organizacao_id': '11gt',
            'role_ids': [USER, role_id],
            'role_ids_atuais': [USER],
        },
        headers=_auth(sysadmin_token),
    )
    assert atribuido.status_code == HTTPStatus.OK

    liberado = await client.get(url, headers=_auth(nonadmin_token))
    assert liberado.status_code == HTTPStatus.OK

    editado = await _editar(client, sysadmin_token, role_id, atuais=[view])
    assert editado.status_code == HTTPStatus.OK
    # A sessão é compartilhada entre as requisições do teste; em produção
    # cada uma abre a sua, sem as coleções já carregadas.
    session.expunge_all()

    revogado = await client.get(url, headers=_auth(nonadmin_token))
    assert revogado.status_code == HTTPStatus.FORBIDDEN
    assert revogado.json()['message'] == (
        'Permissão negada: ops.aeronaves.view'
    )


# --- Concorrência --------------------------------------------------------- #


async def _setup_concorrente(engine):
    async with AsyncSession(engine, expire_on_commit=False) as setup:
        alvo = UserFactory()
        role = Roles(name='Perfil concorrente', description='desc')
        setup.add_all([alvo, role])
        await setup.commit()
    return alvo, role


async def _limpar_concorrente(engine, user_id, role_id):
    async with AsyncSession(engine) as limpeza:
        await limpeza.execute(
            delete(UserRole).where(UserRole.user_id == user_id)
        )
        await limpeza.execute(delete(Roles).where(Roles.id == role_id))
        await limpeza.execute(delete(User).where(User.id == user_id))
        await limpeza.commit()


async def test_excluir_espera_vinculo_em_gravacao_e_responde_409(
    session, users
):
    admin, _ = users
    engine = session.bind.engine
    alvo, role = await _setup_concorrente(engine)

    try:
        async with (
            AsyncSession(engine) as a,
            AsyncSession(engine) as b,
            AsyncSession(engine) as observer,
        ):
            a.add(
                UserRole(
                    user_id=alvo.id, role_id=role.id, organizacao_id='11gt'
                )
            )
            await a.flush()
            holder, waiter = await pid(a), await pid(b)
            tarefa = asyncio.create_task(delete_role(role.id, b, admin))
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
    finally:
        await _limpar_concorrente(engine, alvo.id, role.id)


async def test_vinculo_espera_exclusao_em_andamento_e_responde_404(
    session, users
):
    admin, _ = users
    engine = session.bind.engine
    alvo, role = await _setup_concorrente(engine)

    try:
        async with (
            AsyncSession(engine) as a,
            AsyncSession(engine) as b,
            AsyncSession(engine) as observer,
        ):
            await a.execute(delete(Roles).where(Roles.id == role.id))
            holder, waiter = await pid(a), await pid(b)
            tarefa = asyncio.create_task(
                set_user_roles(
                    alvo.id,
                    UserRolesUpdate(
                        organizacao_id='11gt',
                        role_ids=[role.id],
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

        assert erro.value.status_code == HTTPStatus.NOT_FOUND
    finally:
        await _limpar_concorrente(engine, alvo.id, role.id)
