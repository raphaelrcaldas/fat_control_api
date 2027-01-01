"""Chamadas simultâneas de `cadastrar_etapas`, com sessões e commits reais."""

import asyncio
import contextlib

import pytest
from fastmcp.exceptions import ToolError
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from fcontrol_api.mcp_server import acesso
from fcontrol_api.mcp_server.tools.etapas import cadastro
from fcontrol_api.mcp_server.tools.etapas.ficha import regras_atuais
from fcontrol_api.models.estatistica.etapa import Etapa, Missao
from fcontrol_api.models.security.logs import UserActionLog
from fcontrol_api.models.security.mcp import McpPrevia, McpToken
from fcontrol_api.models.security.resources import UserRole
from fcontrol_api.models.shared.aeronaves import Aeronave
from fcontrol_api.models.shared.users import User
from fcontrol_api.services.mcp_tokens import gerar_token
from tests.api.mcp.apoio import _chamar
from tests.concorrencia import aguardar_lock, encerrar, pid
from tests.factories import UserFactory

pytestmark = pytest.mark.anyio

ETAPA = {
    'data': '2026-09-07',
    'origem': 'SBGL',
    'destino': 'SBBR',
    'dep': '10:00',
    'arr': '11:00',
    'tvoo': 60,
    'anv': '2899',
    'pousos': 1,
}


@pytest.fixture
async def banco(database_url, run_migrations, seed_data, monkeypatch):
    """Dados gravados de fato, uma sessão por uso no MCP, limpeza no fim."""
    engine = create_async_engine(
        database_url.replace('psycopg2', 'asyncpg'), echo=False
    )

    @contextlib.asynccontextmanager
    async def _abrir():
        async with AsyncSession(engine, expire_on_commit=False) as sessao:
            yield sessao

    async with AsyncSession(engine, expire_on_commit=False) as sessao:
        user = UserFactory()
        user.first_login = False
        sessao.add_all([
            user,
            Aeronave(matricula='2899', active=True, sit='DI', obs=None),
        ])
        await sessao.flush()
        sessao.add(UserRole(user_id=user.id, role_id=1, organizacao_id='11gt'))
        _, token = await gerar_token(
            sessao,
            user_id=user.id,
            uae='11gt',
            nome='concorrente',
            dias=30,
            pode_cadastrar=True,
        )
        await sessao.commit()
    monkeypatch.setattr(acesso, 'abrir_sessao', _abrir)

    yield engine, token

    async with AsyncSession(engine) as sessao:
        tokens = select(McpToken.id).where(McpToken.user_id == user.id)
        missoes = select(Etapa.missao_id).where(Etapa.anv == '2899')
        ids = list(await sessao.scalars(missoes))
        await sessao.execute(
            delete(McpPrevia).where(McpPrevia.token_id.in_(tokens))
        )
        await sessao.execute(delete(Etapa).where(Etapa.anv == '2899'))
        await sessao.execute(delete(Missao).where(Missao.id.in_(ids)))
        for modelo in (UserActionLog, McpToken, UserRole):
            await sessao.execute(
                delete(modelo).where(modelo.user_id == user.id)
            )
        await sessao.execute(delete(User).where(User.id == user.id))
        await sessao.execute(
            delete(Aeronave).where(Aeronave.matricula == '2899')
        )
        await sessao.commit()
    await engine.dispose()


async def _previa(cliente_mcp, token, titulo):
    resposta = await _chamar(
        cliente_mcp,
        token,
        'validar_etapas',
        versao_regras=regras_atuais()[1],
        titulo=titulo,
        etapas=[ETAPA],
    )
    assert resposta['ok'], resposta['erros']
    return resposta['previa_id']


async def _disputar(cliente_mcp, banco, monkeypatch, previas, **espera):
    """Segura a 1ª chamada antes de inserir e prova que a 2ª espera por ela."""
    engine, token = banco
    dentro, liberar = asyncio.Event(), asyncio.Event()
    donos, sessoes = [], []
    original = cadastro.inserir_etapas
    contexto = cadastro.contexto

    # O pid da sessão da tool: cada requisição do cliente também abre sessões
    # para conferir o token
    @contextlib.asynccontextmanager
    async def _contexto(*args, **kwargs):
        async with contexto(*args, **kwargs) as ctx:
            sessoes.append(await pid(ctx.session))
            yield ctx

    async def _inserir(sessao, *args):
        donos.append(await pid(sessao))
        dentro.set()
        await asyncio.wait_for(liberar.wait(), 20)
        return await original(sessao, *args)

    monkeypatch.setattr(cadastro, 'contexto', _contexto)
    monkeypatch.setattr(cadastro, 'inserir_etapas', _inserir)

    def _chamada(previa):
        return asyncio.create_task(
            _chamar(cliente_mcp, token, 'cadastrar_etapas', previa_id=previa)
        )

    tarefas = []
    async with AsyncSession(engine) as observador:
        try:
            tarefas.append(_chamada(previas[0]))
            await asyncio.wait_for(dentro.wait(), 20)
            tarefas.append(_chamada(previas[1]))
            async with asyncio.timeout(20):
                while len(sessoes) < 2:
                    await asyncio.sleep(0.02)
            assert await aguardar_lock(
                observador,
                tarefas[1],
                pid=sessoes[1],
                bloqueador=donos[0],
                **espera,
            )
            liberar.set()
            return await asyncio.gather(*tarefas, return_exceptions=True)
        finally:
            liberar.set()
            await encerrar(tarefas)


async def _missoes(engine) -> list[int]:
    async with AsyncSession(engine) as sessao:
        return list(
            await sessao.scalars(
                select(Etapa.missao_id).where(Etapa.anv == '2899')
            )
        )


async def test_mesma_previa_em_paralelo_cria_uma_missao(
    cliente_mcp, banco, monkeypatch
):
    previa = await _previa(cliente_mcp, banco[1], '301')

    primeira, segunda = await _disputar(
        cliente_mcp,
        banco,
        monkeypatch,
        [previa, previa],
        tabela='security.mcp_previas',
    )

    assert primeira['ja_cadastrada'] is False
    assert segunda == {**primeira, 'ja_cadastrada': True}
    assert await _missoes(banco[0]) == [primeira['missao_id']]


async def test_previas_diferentes_no_mesmo_horario_gravam_uma(
    cliente_mcp, banco, monkeypatch
):
    previas = [
        await _previa(cliente_mcp, banco[1], titulo)
        for titulo in ('302', '303')
    ]

    primeira, segunda = await _disputar(
        cliente_mcp,
        banco,
        monkeypatch,
        previas,
        advisory=(cadastro.TRAVA_CADASTRO, 0),
    )

    assert isinstance(segunda, ToolError)
    assert 'Colisao' in str(segunda)
    assert await _missoes(banco[0]) == [primeira['missao_id']]
