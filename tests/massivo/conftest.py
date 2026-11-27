"""Infraestrutura dos testes massivos do cache de custos (CEGEP).

Rodam contra uma cópia descartável do banco dev, no container local, e só
quando `CEGEP_MASSIVO_ADMIN_URL` está definida: a URL (driver asyncpg) da
base de manutenção `postgres` do mesmo servidor. O template é
`app_db_cache_base`, que já está no head das migrations; o único banco que
estes testes criam e apagam é `app_db_cache_run`. A URL carrega a senha e
só existe na variável de ambiente.

`CEGEP_MASSIVO_SAIDA` escolhe a pasta dos CSVs e do `massivo-resumo.json`;
sem ela, vão para o diretório temporário da sessão do pytest.
"""

import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.pool import NullPool

from fcontrol_api.models.shared.users import User

VARIAVEL_ADMIN = 'CEGEP_MASSIVO_ADMIN_URL'
BANCO_TEMPLATE = 'app_db_cache_base'
BANCO_RUN = 'app_db_cache_run'
ORG = '11gt'
# O servidor local tem 100 conexões e os servidores de desenvolvimento do
# usuário usam algumas: 30 sessões simultâneas mais as de conferência.
CONEXOES = 38
TIMEOUT_COMANDO = 120


@dataclass(eq=False)
class Banco:
    """A cópia `app_db_cache_run` e o engine dela (sem a senha no repr)."""

    engine: AsyncEngine
    sessao: async_sessionmaker
    admin: User


@dataclass(frozen=True)
class Resposta:
    """Resultado de uma rota chamada como função."""

    status: int
    detail: str | None = None
    message: str | None = None
    data: Any = None

    @property
    def ok(self) -> bool:
        return self.status == 200


def _engine_admin() -> AsyncEngine:
    return create_async_engine(
        os.environ[VARIAVEL_ADMIN],
        isolation_level='AUTOCOMMIT',
        poolclass=NullPool,
    )


async def _ddl(comando: str) -> None:
    # Só `BANCO_RUN` entra nos comandos: o nome é constante deste módulo.
    engine = _engine_admin()
    try:
        async with engine.connect() as conexao:
            await conexao.execute(text(comando))
    finally:
        await engine.dispose()


async def recriar_banco_run() -> None:
    assert BANCO_RUN == 'app_db_cache_run'
    await _ddl(f'DROP DATABASE IF EXISTS {BANCO_RUN} WITH (FORCE)')
    await _ddl(f'CREATE DATABASE {BANCO_RUN} TEMPLATE {BANCO_TEMPLATE}')


@pytest.fixture(scope='session')
def saida(tmp_path_factory) -> Path:
    pasta = os.environ.get('CEGEP_MASSIVO_SAIDA')
    destino = (
        Path(pasta) if pasta else tmp_path_factory.mktemp('cegep-massivo')
    )
    destino.mkdir(parents=True, exist_ok=True)
    return destino


@pytest.fixture(scope='session')
def registrar_resumo(saida):
    """Grava os números de um cenário em `massivo-resumo.json`, preservando
    os dos demais."""
    arquivo = saida / 'massivo-resumo.json'

    def registrar(cenario: str, dados: dict) -> None:
        atual = (
            json.loads(arquivo.read_text(encoding='utf-8'))
            if arquivo.exists()
            else {}
        )
        atual[cenario] = dados
        arquivo.write_text(
            json.dumps(atual, ensure_ascii=False, indent=2, default=str),
            encoding='utf-8',
        )

    return registrar


@pytest.fixture
async def banco_run(request):
    """Cópia limpa do banco dev para um cenário.

    O banco só é apagado no fim quando nenhum teste da sessão falhou: com
    falha, ele fica para a investigação (o próximo cenário o recria).
    """
    await recriar_banco_run()
    url = make_url(os.environ[VARIAVEL_ADMIN]).set(database=BANCO_RUN)
    engine = create_async_engine(
        url,
        pool_size=CONEXOES,
        max_overflow=0,
        pool_timeout=TIMEOUT_COMANDO,
        connect_args={'command_timeout': TIMEOUT_COMANDO},
    )
    sessao = async_sessionmaker(engine, expire_on_commit=False)
    async with sessao() as session:
        admin_id = await session.scalar(
            text(
                'SELECT ur.user_id FROM security.user_roles ur '
                'JOIN security.roles r ON r.id = ur.role_id '
                "WHERE lower(r.name) = 'admin' AND ur.organizacao_id = :org "
                'ORDER BY ur.user_id LIMIT 1'
            ),
            {'org': ORG},
        )
        admin = await session.get(User, admin_id)
    banco = Banco(engine=engine, sessao=sessao, admin=admin)
    try:
        yield banco
    finally:
        await engine.dispose()
    if request.session.testsfailed == 0:
        await _ddl(f'DROP DATABASE IF EXISTS {BANCO_RUN} WITH (FORCE)')


async def chamar(banco: Banco, rota, **kwargs) -> Resposta:
    """Chama uma função de rota numa sessão própria, como o `get_session`
    faz: `HTTPException` vira `Resposta` e a sessão é fechada (rollback)."""
    async with banco.sessao() as session:
        try:
            resultado = await rota(session=session, **kwargs)
        except HTTPException as exc:
            await session.rollback()
            return Resposta(status=exc.status_code, detail=str(exc.detail))
    return Resposta(
        status=200,
        message=getattr(resultado, 'message', None),
        data=getattr(resultado, 'data', None),
    )
