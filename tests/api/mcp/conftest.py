"""Servidor MCP por HTTP: um `McpSobDemanda` novo por teste."""

import asyncio
import contextlib
from datetime import time

import httpx2
import pytest
from fastmcp import Client
from fastmcp.client.transports import StreamableHttpTransport

from fcontrol_api.app import app
from fcontrol_api.mcp_server import acesso
from fcontrol_api.mcp_server.sob_demanda import McpSobDemanda
from fcontrol_api.models.estatistica.esf_aer import EsforcoAereo
from fcontrol_api.models.estatistica.etapa import (
    Etapa,
    Missao,
    OIEtapa,
    TipoMissao,
    TripEtapa,
)
from fcontrol_api.models.security.resources import UserRole
from fcontrol_api.models.shared.aeronaves import Aeronave
from fcontrol_api.services.mcp_tokens import gerar_token
from tests.api.mcp.apoio import DIA, NOME_COMPLETO, _nova_etapa
from tests.factories import TripFactory, UserFactory

BASE = 'http://testserver'


@pytest.fixture
def sessao_mcp(session, monkeypatch):
    """Entrega a sessão do teste ao MCP, um uso por vez."""
    trava = asyncio.Lock()

    @contextlib.asynccontextmanager
    async def _abrir():
        async with trava:
            yield session

    monkeypatch.setattr(acesso, 'abrir_sessao', _abrir)
    return session


@pytest.fixture
async def servidor(sessao_mcp):
    sob_demanda = McpSobDemanda(app)
    yield sob_demanda
    if sob_demanda.tarefa:
        sob_demanda.tarefa.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await sob_demanda.tarefa


@pytest.fixture
async def http(servidor):
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=servidor), base_url=BASE
    ) as cliente:
        yield cliente


@pytest.fixture
def cliente_mcp(servidor):
    """Factory de cliente MCP autenticado com o token dado."""

    def _fabrica(**kwargs):
        return httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=servidor), **kwargs
        )

    def _cliente(token: str, **opcoes) -> Client:
        return Client(
            StreamableHttpTransport(
                f'{BASE}/mcp', auth=token, httpx_client_factory=_fabrica
            ),
            **opcoes,
        )

    return _cliente


@pytest.fixture
def criar_token_mcp(session):
    async def _criar(user, *, uae='11gt', pode_cadastrar=False):
        user.first_login = False
        registro, valor = await gerar_token(
            session,
            user_id=user.id,
            uae=uae,
            nome='teste',
            dias=30,
            pode_cadastrar=pode_cadastrar,
        )
        await session.commit()
        return registro, valor

    return _criar


@pytest.fixture
async def admin(users, session):
    """Primeiro usuário com vínculo admin na '11gt'."""
    user, _ = users
    session.add(UserRole(user_id=user.id, role_id=1, organizacao_id='11gt'))
    await session.commit()
    return user


@pytest.fixture
async def valor(admin, criar_token_mcp):
    _, token = await criar_token_mcp(admin)
    return token


@pytest.fixture
async def cenario(session):
    """Dois tripulantes na '11gt', um na '1gt' e três etapas."""
    pessoas = [
        UserFactory(nome_guerra='alfa', nome_completo=NOME_COMPLETO),
        UserFactory(nome_guerra='bravo'),
        UserFactory(nome_guerra='alfaoutro', unidade='1gt'),
    ]
    session.add_all(pessoas)
    await session.flush()
    alfa = TripFactory(user_id=pessoas[0].id, trig='ALF', func='pil')
    bravo = TripFactory(user_id=pessoas[1].id, trig='BRV', func='mc')
    fora = TripFactory(
        user_id=pessoas[2].id, trig='ALX', uae='1gt', proj='c-130'
    )
    curto = EsforcoAereo(
        tipo='AVIAO',
        modelo='C-105',
        grupo='COMAE',
        prog='TRP',
        sub_prog=None,
        aplicacao=None,
    )
    longo = EsforcoAereo(
        tipo='AVIAO',
        modelo='C-105',
        grupo='COMAE',
        prog='SAR',
        sub_prog=None,
        aplicacao=None,
    )
    tipo = TipoMissao(cod='33TT', desc='Transporte')
    missao = Missao(titulo='104', obs='ficha', uae='11gt')
    session.add(Aeronave(matricula='2853', active=True, sit='DI', obs=None))
    session.add_all([alfa, bravo, fora, curto, longo, tipo, missao])
    await session.flush()

    etapas = [
        Etapa(
            missao_id=missao.id,
            obs=None,
            data=DIA,
            origem='SBGL',
            destino='SBBR',
            dep=time(hora),
            arr=time(hora + 1),
            anv='2853',
            pousos=1,
            tow=None,
            pax=4,
            carga=0,
            comb=None,
            lub=None,
            nivel=None,
            sagem=False,
            parte1=False,
        )
        for hora in (8, 10, 12)
    ]
    session.add_all(etapas)
    await session.flush()
    for etapa, esf, trip in zip(
        etapas, (curto, longo, curto), (alfa, alfa, bravo), strict=True
    ):
        session.add(
            OIEtapa(
                etapa_id=etapa.id,
                esf_aer_id=esf.id,
                tipo_missao_id=tipo.id,
                reg='d',
                tvoo=60,
            )
        )
        session.add(
            TripEtapa(
                etapa_id=etapa.id,
                trip_id=trip.id,
                func=trip.func,
                func_bordo='1P' if trip.func == 'pil' else 'MC',
            )
        )

    # Voo da '1gt' na mesma aeronave, no mesmo dia e com o mesmo esforço
    missao_1gt = Missao(titulo='900', obs=None, uae='1gt')
    session.add(missao_1gt)
    await session.flush()
    etapa_1gt = _nova_etapa(missao_1gt.id, DIA)
    session.add(etapa_1gt)
    await session.flush()
    session.add_all([
        OIEtapa(
            etapa_id=etapa_1gt.id,
            esf_aer_id=curto.id,
            tipo_missao_id=tipo.id,
            reg='d',
            tvoo=35,
        ),
        TripEtapa(
            etapa_id=etapa_1gt.id,
            trip_id=fora.id,
            func='pil',
            func_bordo='1P',
        ),
    ])
    await session.commit()
    return {
        'etapa_1gt': etapa_1gt.id,
        'missao': missao.id,
        'alfa': alfa.id,
        'fora': fora.id,
        'esf': curto.id,
        'etapas': [e.id for e in etapas],
    }
