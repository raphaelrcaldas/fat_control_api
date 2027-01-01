"""Envios simultâneos não gravam períodos cruzados (sessões próprias, com
commit).
"""

import asyncio
from datetime import date
from http import HTTPStatus

import pytest
from fastapi import HTTPException
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from fcontrol_api.models.security.logs import UserActionLog
from fcontrol_api.models.shared.operacao import Operacao, OperacaoPessoal
from fcontrol_api.models.shared.users import User
from fcontrol_api.routers.ops.operacoes import (
    add_pessoal,
    add_pessoal_lote,
    update_pessoal,
)
from fcontrol_api.schemas.ops.operacao import (
    OperacaoPessoalIn,
    OperacaoPessoalLote,
)
from tests.concorrencia import aguardar_lock, encerrar, pid
from tests.factories import OperacaoFactory, UserFactory

pytestmark = pytest.mark.anyio

PERIODO = {
    'func': 'Apoio',
    'sit': 'd',
    'data_ingresso': date(2025, 6, 2),
    'data_regresso': date(2025, 6, 8),
}


@pytest.fixture
async def gravados(session):
    """Operação e militar commitados, com dois períodos que não se cruzam."""
    engine = session.bind.engine
    async with AsyncSession(engine, expire_on_commit=False) as s:
        militar = UserFactory(unidade='11gt')
        s.add(militar)
        await s.flush()
        op = OperacaoFactory(created_by=militar.id)
        s.add(op)
        await s.flush()
        periodos = [
            OperacaoPessoal(
                operacao_id=op.id,
                user_id=militar.id,
                func='Apoio',
                sit='d',
                data_ingresso=dia,
                data_regresso=dia,
            )
            for dia in (date(2025, 6, 20), date(2025, 6, 25))
        ]
        s.add_all(periodos)
        await s.commit()

    yield op, militar, [p.id for p in periodos]

    async with AsyncSession(engine) as s:
        await s.execute(
            delete(UserActionLog).where(UserActionLog.user_id == militar.id)
        )
        # Os períodos saem na cascata.
        await s.execute(delete(Operacao).where(Operacao.id == op.id))
        await s.execute(delete(User).where(User.id == militar.id))
        await s.commit()


def _envios(rota, op, militar, periodo_ids):
    """Os dois envios simultâneos, que juntos cruzariam períodos."""
    individual = OperacaoPessoalIn(user_id=militar.id, **PERIODO)
    lote = OperacaoPessoalLote(user_ids=[militar.id], **PERIODO)

    def _envio(periodo_id):
        if rota == 'post':
            return lambda s: add_pessoal(op.id, individual, s, '11gt', militar)
        if rota == 'lote':
            return lambda s: add_pessoal_lote(op.id, lote, s, '11gt', militar)
        # Cada PUT leva um período diferente para as mesmas datas.
        return lambda s: update_pessoal(
            op.id, periodo_id, individual, s, '11gt', militar
        )

    return [_envio(periodo_id) for periodo_id in periodo_ids]


async def _status(tarefa):
    try:
        await tarefa
    except HTTPException as erro:
        return erro.status_code
    return HTTPStatus.OK


@pytest.mark.parametrize('rota', ['post', 'lote', 'put'])
async def test_envios_simultaneos_nao_cruzam_periodos(session, gravados, rota):
    engine = session.bind.engine
    op, militar, periodo_ids = gravados
    primeiro, segundo = _envios(rota, op, militar, periodo_ids)
    async with (
        AsyncSession(engine, expire_on_commit=False) as a,
        AsyncSession(engine, expire_on_commit=False) as b,
        AsyncSession(engine) as observer,
    ):
        # O primeiro para depois de conferir e antes de confirmar a gravação.
        parada, liberar = asyncio.Event(), asyncio.Event()
        commit = a.commit

        async def commit_parado():
            await a.flush()
            parada.set()
            await liberar.wait()
            await commit()

        a.commit = commit_parado
        holder, waiter = await pid(a), await pid(b)
        tarefas = []
        try:
            tarefas.append(t1 := asyncio.create_task(_status(primeiro(a))))
            async with asyncio.timeout(10):
                await parada.wait()
            tarefas.append(t2 := asyncio.create_task(_status(segundo(b))))
            # Sem a trava, o segundo termina sem esperar.
            await aguardar_lock(observer, t2, pid=waiter, bloqueador=holder)
            liberar.set()
            resultados = [await t1, await t2]
        finally:
            await encerrar(tarefas)

    assert resultados == [HTTPStatus.OK, HTTPStatus.CONFLICT]
    async with AsyncSession(engine) as s:
        no_periodo = await s.scalars(
            select(OperacaoPessoal.id).where(
                OperacaoPessoal.operacao_id == op.id,
                OperacaoPessoal.data_ingresso <= PERIODO['data_regresso'],
                OperacaoPessoal.data_regresso >= PERIODO['data_ingresso'],
            )
        )
        assert len(no_periodo.all()) == 1
