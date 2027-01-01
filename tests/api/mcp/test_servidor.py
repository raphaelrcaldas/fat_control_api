"""Infraestrutura do `/mcp`: autenticação, partida, contexto e acesso."""

import asyncio
import contextlib
import importlib
import logging
import subprocess
import sys
import threading
from datetime import datetime, timedelta, timezone
from http import HTTPStatus

import pytest
from fastmcp.exceptions import ToolError
from sqlalchemy import delete
from sqlalchemy.future import select

from fcontrol_api.app import app
from fcontrol_api.mcp_server import servidor
from fcontrol_api.mcp_server.sob_demanda import McpSobDemanda
from fcontrol_api.mcp_server.tools.etapas import consultas
from fcontrol_api.models.security.resources import RolePermissions, UserRole
from tests.api.mcp.apoio import _chamar

pytestmark = pytest.mark.anyio

TOOLS = {
    'regras_da_ficha',
    'buscar_tripulante',
    'buscar_esforco_aereo',
    'listar_tipos_missao',
    'buscar_etapas',
    'horas_tripulante',
    'resumo_esforco_aereo',
    'validar_etapas',
    'cadastrar_etapas',
}
# Tools que gravam; as demais são só de leitura
GRAVAM = {'validar_etapas', 'cadastrar_etapas'}
DESCOBERTA_OAUTH = (
    '/.well-known/oauth-protected-resource',
    '/.well-known/oauth-authorization-server',
    '/.well-known/openid-configuration',
)


async def _status(http, token=None) -> int:
    headers = {'Authorization': f'Bearer {token}'} if token else {}
    resposta = await http.post('/mcp', json={}, headers=headers)
    return resposta.status_code


async def test_sem_token_401(http):
    assert await _status(http) == HTTPStatus.UNAUTHORIZED


async def test_token_vencido_401(http, admin, criar_token_mcp, session):
    registro, token = await criar_token_mcp(admin)
    registro.expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
    await session.commit()

    assert await _status(http, token) == HTTPStatus.UNAUTHORIZED


async def test_jwt_do_login_401(http, token):
    assert await _status(http, token) == HTTPStatus.UNAUTHORIZED


async def test_outra_rota_segue_para_o_app(http):
    publica = await http.get('/openapi.json')
    protegida = await http.get('/users/me')

    assert publica.status_code == HTTPStatus.OK
    assert protegida.json()['message'] == 'Token não fornecido'


def test_app_usa_o_mcp_por_fora_dos_middlewares():
    assert app.user_middleware[0].cls is McpSobDemanda


def test_importar_app_nao_carrega_o_fastmcp():
    codigo = (
        'import sys, fcontrol_api.app; '
        "sys.exit('fastmcp' in sys.modules or 'mcp' in sys.modules)"
    )
    processo = subprocess.run(
        [sys.executable, '-c', codigo], capture_output=True, check=False
    )

    assert processo.returncode == 0, processo.stderr.decode()


async def test_falha_ao_iniciar_nao_fica_em_cache(
    http, valor, monkeypatch, cliente_mcp
):
    original = servidor.criar_mcp
    chamadas = []

    def _criar():
        chamadas.append(1)
        if len(chamadas) == 1:
            raise RuntimeError('falhou')
        return original()

    monkeypatch.setattr(servidor, 'criar_mcp', _criar)

    with pytest.raises(RuntimeError, match='falhou'):
        await _status(http, valor)

    async with cliente_mcp(valor) as cliente:
        assert await cliente.list_tools()


# `legacy` faz o handshake `initialize`; `auto`, o protocolo sem sessão
@pytest.mark.parametrize('modo', ['auto', 'legacy'])
async def test_lista_as_tools_com_as_anotacoes(cliente_mcp, valor, modo):
    async with cliente_mcp(valor, mode=modo) as cliente:
        tools = await cliente.list_tools()
        instrucoes = cliente.instructions

    assert {t.name for t in tools} == TOOLS
    assert {
        t.name for t in tools if not t.annotations.read_only_hint
    } == GRAVAM
    cadastro = next(t for t in tools if t.name == 'cadastrar_etapas')
    assert cadastro.annotations.destructive_hint is False
    assert cadastro.annotations.idempotent_hint is True
    assert all(t.description for t in tools)
    assert 'regras_da_ficha' in instrucoes


@pytest.mark.parametrize('sufixo', ['', '/', '/mcp'])
@pytest.mark.parametrize('caminho', DESCOBERTA_OAUTH)
async def test_descoberta_oauth_404_sem_carregar_o_mcp(
    http, servidor, caminho, sufixo
):
    resposta = await http.get(f'{caminho}{sufixo}')

    assert resposta.status_code == HTTPStatus.NOT_FOUND
    assert servidor.tarefa is None


async def test_outro_well_known_segue_para_o_app(http):
    resposta = await http.get('/.well-known/openid-configuration-outra')

    assert resposta.status_code == HTTPStatus.UNAUTHORIZED


async def test_vinculo_removido_depois_do_token(
    cliente_mcp, valor, admin, session
):
    await session.execute(delete(UserRole).where(UserRole.user_id == admin.id))
    await session.commit()

    with pytest.raises(ToolError, match='acesso'):
        await _chamar(cliente_mcp, valor, 'listar_tipos_missao')


async def test_permissao_removida_depois_do_token(
    cliente_mcp, users, conceder, criar_token_mcp, session
):
    _, ator = users
    await conceder(ator, 'estatistica.etapas', 'view')
    _, token = await criar_token_mcp(ator)
    assert isinstance(
        await _chamar(cliente_mcp, token, 'listar_tipos_missao'), list
    )

    role_id = await session.scalar(
        select(UserRole.role_id).where(UserRole.user_id == ator.id)
    )
    await session.execute(
        delete(RolePermissions).where(RolePermissions.role_id == role_id)
    )
    await session.commit()

    with pytest.raises(ToolError, match=r'estatistica\.etapas\.view'):
        await _chamar(cliente_mcp, token, 'listar_tipos_missao')


async def test_erro_inesperado_nao_vaza_e_vai_para_o_log(
    cliente_mcp, valor, monkeypatch
):
    async def _estourar(session):
        raise RuntimeError('detalhe-interno')

    monkeypatch.setattr(consultas, 'list_tipos_missao', _estourar)
    registros = []
    coletor = logging.Handler()
    coletor.emit = registros.append
    logging.getLogger('fastmcp').addHandler(coletor)
    try:
        with pytest.raises(ToolError) as erro:
            await _chamar(cliente_mcp, valor, 'listar_tipos_missao')
    finally:
        logging.getLogger('fastmcp').removeHandler(coletor)

    assert 'detalhe-interno' not in str(erro.value)
    assert any(r.exc_info for r in registros)
    assert all(valor not in r.getMessage() for r in registros)


async def test_partida_nao_trava_e_sobrevive_ao_cliente_que_desiste(
    http, valor, monkeypatch, cliente_mcp
):
    entrou, liberar = threading.Event(), threading.Event()
    liberado_a_tempo = []
    importar = importlib.import_module
    criar = servidor.criar_mcp
    criados = []

    def _importar(nome, *args):
        if nome == servidor.__name__:
            entrou.set()
            # Com prazo: se a importação travar o loop, falha sem pendurar
            liberado_a_tempo.append(liberar.wait(5))
        return importar(nome, *args)

    def _criar():
        criados.append(1)
        return criar()

    monkeypatch.setattr(importlib, 'import_module', _importar)
    monkeypatch.setattr(servidor, 'criar_mcp', _criar)

    primeira = asyncio.create_task(_status(http, valor))
    assert await asyncio.to_thread(entrou.wait, 5)
    outra_rota = await http.get('/openapi.json')
    primeira.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await primeira
    liberar.set()

    async with cliente_mcp(valor) as cliente:
        assert await cliente.list_tools()

    assert outra_rota.status_code == HTTPStatus.OK
    assert liberado_a_tempo == [True]
    assert criados == [1]


@pytest.mark.parametrize('credencial', [None, 'jwt', 'Basic fcmcp_x'])
async def test_sem_token_pessoal_401_sem_carregar_o_mcp(
    http, servidor, token, credencial
):
    headers = {}
    if credencial:
        headers['Authorization'] = (
            f'Bearer {token}' if credencial == 'jwt' else credencial
        )

    resposta = await http.post('/mcp', json={}, headers=headers)

    assert resposta.status_code == HTTPStatus.UNAUTHORIZED
    assert resposta.headers['www-authenticate'] == 'Bearer'
    assert resposta.json()['status'] == 'error'
    assert resposta.json()['path'] == '/mcp'
    assert resposta.json()['message']
    assert servidor.tarefa is None


async def test_esquema_bearer_em_minusculas(http, valor):
    resposta = await http.post(
        '/mcp',
        json={'jsonrpc': '2.0', 'id': 1, 'method': 'tools/list'},
        headers={
            'Authorization': f'bearer {valor}',
            'Accept': 'application/json, text/event-stream',
        },
    )

    assert resposta.status_code == HTTPStatus.OK


def test_contexto_dentro_do_limite():
    # Vai em toda conversa
    assert len(servidor.CONTEXTO.read_text(encoding='utf-8')) <= 2000


async def test_cliente_recebe_o_contexto(cliente_mcp, valor):
    async with cliente_mcp(valor) as cliente:
        instrucoes = cliente.instructions

    assert instrucoes == servidor.CONTEXTO.read_text(encoding='utf-8')
