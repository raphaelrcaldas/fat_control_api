"""Sessão dos testes dos scripts de manutenção.

Os scripts confirmam e revertem a própria transação (`commit` por lote,
`rollback` na simulação). A sessão raiz, ligada à transação externa do
teste, repassaria o `rollback` a toda a transação e apagaria o cenário
montado; aqui cada `commit`/`rollback` do script age só num SAVEPOINT.
"""

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine


@pytest.fixture
async def session(database_url, run_migrations, seed_data):
    engine = create_async_engine(
        database_url.replace('psycopg2', 'asyncpg'), echo=False
    )
    async with engine.connect() as connection:
        transaction = await connection.begin()
        session = AsyncSession(
            bind=connection,
            expire_on_commit=False,
            join_transaction_mode='create_savepoint',
        )

        yield session

        await session.close()
        await transaction.rollback()

    await engine.dispose()
