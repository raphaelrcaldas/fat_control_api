"""Token pessoal do MCP: rotas, verificação e revogação por troca de senha."""

import hashlib
from datetime import datetime, timedelta, timezone
from http import HTTPStatus

import pytest
from sqlalchemy import func
from sqlalchemy.future import select

from fcontrol_api.models.security.logs import UserActionLog
from fcontrol_api.models.security.mcp import McpToken
from fcontrol_api.models.security.resources import UserRole
from fcontrol_api.security import create_access_token
from fcontrol_api.services.mcp_tokens import (
    gerar_token,
    revogar_tokens_do_usuario,
    verificar_token,
)

pytestmark = pytest.mark.anyio

URL = '/mcp-tokens/'


def _auth(token: str) -> dict:
    return {'Authorization': f'Bearer {token}'}


def _corpo(**extra) -> dict:
    return {'nome': 'notebook', 'senha': 'testtest', **extra}


async def _criar(session, user, **extra) -> tuple[McpToken, str]:
    dados = {
        'uae': '11gt',
        'nome': 'notebook',
        'dias': 90,
        'pode_cadastrar': True,
        **extra,
    }
    registro, valor = await gerar_token(session, user_id=user.id, **dados)
    await session.commit()
    return registro, valor


async def _liberar(session, user) -> None:
    """A fixture `users` nasce com first_login=True."""
    user.first_login = False
    await session.commit()


def _observar_commits(session, monkeypatch, consulta) -> list:
    """Guarda o que `consulta` enxerga no instante de cada commit."""
    vistos = []
    original = session.commit

    async def _commit():
        await session.flush()
        vistos.append(await session.scalar(consulta))
        await original()

    monkeypatch.setattr(session, 'commit', _commit)
    return vistos


def _revogado_em(registro):
    return select(McpToken.revoked_at).where(McpToken.id == registro.id)


def _contar_commits(session, monkeypatch) -> list[int]:
    commits = []
    original = session.commit

    async def _commit():
        commits.append(1)
        await original()

    monkeypatch.setattr(session, 'commit', _commit)
    return commits


async def test_criar_devolve_token_e_guarda_so_o_hash(
    client, token, users, session, monkeypatch
):
    user, _ = users
    await _liberar(session, user)
    vistos = _observar_commits(
        session, monkeypatch, select(McpToken.token_hash)
    )

    resp = await client.post(URL, headers=_auth(token), json=_corpo())

    assert resp.status_code == HTTPStatus.CREATED
    data = resp.json()['data']
    valor = data['token']
    assert valor.startswith('fcmcp_')
    assert vistos == [hashlib.sha256(valor.encode()).hexdigest()]

    registro = await session.scalar(
        select(McpToken).where(McpToken.id == data['id'])
    )
    assert registro.token_hash == hashlib.sha256(valor.encode()).hexdigest()
    assert registro.user_id == user.id
    assert registro.uae == '11gt'
    assert registro.nome == 'notebook'
    assert registro.pode_cadastrar is True
    assert registro.revoked_at is None
    assert registro.last_used_at is None
    prazo = registro.expires_at - datetime.now(timezone.utc)
    assert timedelta(days=89) < prazo <= timedelta(days=90)
    assert valor not in repr(registro)
    assert registro.token_hash not in repr(registro)

    log = await session.scalar(
        select(UserActionLog).where(
            UserActionLog.resource == 'mcp.tokens',
            UserActionLog.resource_id == registro.id,
            UserActionLog.action == 'create',
        )
    )
    assert log.user_id == user.id
    gravado = f'{log.before} {log.after}'
    assert valor not in gravado
    assert registro.token_hash not in gravado


async def test_criar_com_prazo_e_somente_consulta(
    client, token, users, session
):
    await _liberar(session, users[0])

    resp = await client.post(
        URL,
        headers=_auth(token),
        json=_corpo(dias=30, pode_cadastrar=False),
    )

    assert resp.status_code == HTTPStatus.CREATED
    data = resp.json()['data']
    assert data['pode_cadastrar'] is False
    prazo = datetime.fromisoformat(data['expires_at']) - datetime.now(
        timezone.utc
    )
    assert timedelta(days=29) < prazo <= timedelta(days=30)


async def test_criar_senha_errada_nao_grava(client, token, users, session):
    await _liberar(session, users[0])

    resp = await client.post(
        URL, headers=_auth(token), json=_corpo(senha='errada')
    )

    assert resp.status_code == HTTPStatus.BAD_REQUEST
    assert resp.json()['message'] == 'Senha incorreta'
    assert await session.scalar(select(func.count(McpToken.id))) == 0


async def test_criar_sem_permissao(client, token_sem_perm):
    resp = await client.post(URL, headers=_auth(token_sem_perm), json=_corpo())

    assert resp.status_code == HTTPStatus.FORBIDDEN
    assert resp.json()['message'] == 'Permissão negada: mcp.tokens.create'


async def test_criar_com_a_permissao_concedida(
    client, users, session, conceder, make_org_token
):
    user, _ = users
    await _liberar(session, user)
    await conceder(user, 'mcp.tokens', 'create')
    tok = await make_org_token(user)

    resp = await client.post(URL, headers=_auth(tok), json=_corpo())

    assert resp.status_code == HTTPStatus.CREATED


async def test_criar_usa_a_organizacao_ativa(
    client, users, session, make_org_token
):
    user, _ = users
    await _liberar(session, user)
    session.add(UserRole(user_id=user.id, role_id=1, organizacao_id='1gt'))
    await session.commit()
    tok = await make_org_token(user, active_org='1gt')

    resp = await client.post(URL, headers=_auth(tok), json=_corpo())

    assert resp.status_code == HTTPStatus.CREATED
    registro = await session.scalar(
        select(McpToken).where(McpToken.id == resp.json()['data']['id'])
    )
    assert registro.uae == '1gt'


async def test_criar_no_primeiro_acesso_nao_grava(
    client, token, users, session
):
    """Sessão antiga: o JWT não diz first_login, mas o banco sim."""
    assert users[0].first_login is True

    resp = await client.post(URL, headers=_auth(token), json=_corpo())

    assert resp.status_code == HTTPStatus.FORBIDDEN
    assert resp.json()['message'] == 'PASSWORD_CHANGE_REQUIRED'
    assert await session.scalar(select(func.count(McpToken.id))) == 0


@pytest.mark.parametrize(
    'extra', [{'dias': 365}, {'nome': 'x' * 81}, {'nome': 'a\u0000b'}]
)
async def test_criar_corpo_invalido(client, token, extra):
    resp = await client.post(URL, headers=_auth(token), json=_corpo(**extra))

    assert resp.status_code == HTTPStatus.UNPROCESSABLE_ENTITY


async def test_listar_so_os_proprios_sem_segredo(
    client, token_sem_perm, users, session
):
    user, other = users
    registro, valor = await _criar(session, user)
    await _criar(session, other)

    resp = await client.get(URL, headers=_auth(token_sem_perm))

    assert resp.status_code == HTTPStatus.OK
    data = resp.json()['data']
    assert [t['id'] for t in data] == [registro.id]
    assert set(data[0]) == {
        'id',
        'nome',
        'uae',
        'pode_cadastrar',
        'created_at',
        'expires_at',
        'revoked_at',
        'last_used_at',
    }
    assert valor not in resp.text
    assert registro.token_hash not in resp.text


async def test_revogar_mantem_a_data_original(
    client, token_sem_perm, users, session
):
    user, _ = users
    registro, _ = await _criar(session, user)

    resp = await client.delete(
        f'{URL}{registro.id}', headers=_auth(token_sem_perm)
    )

    assert resp.status_code == HTTPStatus.OK
    await session.refresh(registro)
    revogado_em = registro.revoked_at
    assert revogado_em is not None

    resp = await client.delete(
        f'{URL}{registro.id}', headers=_auth(token_sem_perm)
    )

    assert resp.status_code == HTTPStatus.OK
    await session.refresh(registro)
    assert registro.revoked_at == revogado_em

    logs = await session.scalars(
        select(UserActionLog).where(
            UserActionLog.resource == 'mcp.tokens',
            UserActionLog.resource_id == registro.id,
            UserActionLog.action == 'revoke',
        )
    )
    logs = logs.all()
    assert len(logs) == 1
    assert registro.token_hash not in f'{logs[0].before} {logs[0].after}'


async def test_revogar_o_de_outro_usuario_404(client, token, users, session):
    _, other = users
    registro, _ = await _criar(session, other)

    resp = await client.delete(f'{URL}{registro.id}', headers=_auth(token))

    assert resp.status_code == HTTPStatus.NOT_FOUND
    assert resp.json()['message'] == 'Token não encontrado'
    await session.refresh(registro)
    assert registro.revoked_at is None


async def test_revogar_id_fora_da_faixa(client, token):
    resp = await client.delete(f'{URL}2147483648', headers=_auth(token))

    assert resp.status_code == HTTPStatus.UNPROCESSABLE_ENTITY


async def test_verificar_token_valido(users, session):
    user, _ = users
    await _liberar(session, user)
    registro, valor = await _criar(session, user)

    achado = await verificar_token(session, valor)

    assert achado.id == registro.id
    await session.refresh(registro)
    assert registro.last_used_at is not None
    assert registro.last_used_at.utcoffset() == timedelta(0)


async def test_verificar_token_inexistente(session):
    assert await verificar_token(session, 'fcmcp_nao-existe') is None


@pytest.mark.parametrize(
    'caso', ['vencido', 'revogado', 'inativo', 'first_login']
)
async def test_verificar_token_recusado(users, session, caso):
    user, _ = users
    await _liberar(session, user)
    registro, valor = await _criar(session, user)
    agora = datetime.now(timezone.utc)

    if caso == 'vencido':
        registro.expires_at = agora - timedelta(seconds=1)
    elif caso == 'revogado':
        registro.revoked_at = agora
    elif caso == 'inativo':
        user.active = False
    else:
        user.first_login = True
    await session.commit()

    assert await verificar_token(session, valor) is None
    await session.refresh(registro)
    assert registro.last_used_at is None


async def test_revogar_tokens_do_usuario_sem_commit(
    users, session, monkeypatch
):
    user, other = users
    meu, _ = await _criar(session, user)
    alheio, _ = await _criar(session, other)
    commits = _contar_commits(session, monkeypatch)

    await revogar_tokens_do_usuario(session, user.id)

    assert not commits
    await session.refresh(meu)
    await session.refresh(alheio)
    assert meu.revoked_at is not None
    assert alheio.revoked_at is None


async def test_change_pwd_revoga_os_tokens(
    client, users, session, monkeypatch
):
    user, other = users
    meu, _ = await _criar(session, user)
    alheio, _ = await _criar(session, other)
    tok = create_access_token({
        'user_id': user.id,
        'app_client': 'test-client',
        'first_login': True,
    })
    vistos = _observar_commits(session, monkeypatch, _revogado_em(meu))

    resp = await client.post(
        '/users/change-pwd',
        headers=_auth(tok),
        json={'new_pwd': 'NovaSenha1!'},
    )

    assert resp.status_code == HTTPStatus.OK
    assert len(vistos) == 1
    assert vistos[0] is not None
    await session.refresh(meu)
    await session.refresh(alheio)
    assert meu.revoked_at is not None
    assert alheio.revoked_at is None


async def test_reset_pwd_revoga_os_tokens_do_alvo(
    client, token, users, session, monkeypatch
):
    user, other = users
    meu, _ = await _criar(session, user)
    alvo, _ = await _criar(session, other)
    vistos = _observar_commits(session, monkeypatch, _revogado_em(alvo))

    resp = await client.post(
        '/users/reset-pwd',
        headers=_auth(token),
        params={'user_id': other.id},
    )

    assert resp.status_code == HTTPStatus.OK
    assert len(vistos) == 1
    assert vistos[0] is not None
    await session.refresh(meu)
    await session.refresh(alvo)
    assert alvo.revoked_at is not None
    assert meu.revoked_at is None


async def test_token_mcp_nao_autentica_a_api(client, users, session):
    user, _ = users
    await _liberar(session, user)
    _, valor = await _criar(session, user)

    resp = await client.get('/users/me', headers=_auth(valor))

    assert resp.status_code == HTTPStatus.UNAUTHORIZED
