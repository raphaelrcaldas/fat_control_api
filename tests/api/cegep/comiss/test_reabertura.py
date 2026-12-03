"""Reabertura de comissionamento fechado: as missões que deixam de estar
congeladas são recalculadas com as referências vigentes (decisão do dono,
2026-11-27), com histórico de origem `reabertura`, e os comissionamentos
abertos afetados são reagregados."""

import asyncio
from datetime import date
from decimal import Decimal
from http import HTTPStatus

import pytest
from fastapi import HTTPException
from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from fcontrol_api.models.cegep.comiss import Comissionamento
from fcontrol_api.models.cegep.diarias import DiariaValor
from fcontrol_api.models.shared.users import User
from fcontrol_api.routers.cegep.comiss import update_cmto
from fcontrol_api.schemas.cegep.comiss import ComissSchema
from fcontrol_api.services.comis import (
    bloquear_comissionamentos,
    bloquear_militar_comiss,
)
from fcontrol_api.services.missao import (
    NAMESPACE_LOCK_MISSAO,
    bloquear_missoes,
)
from tests.api.admin.test_tarifa_cache_v2 import (
    FECHAMENTO,
    FIM,
    INI,
    _cache,
    _cenario_congelado,
    _comiss,
    _custos,
    _diaria_de,
    _historico,
    _missao,
    auth,
)
from tests.api.cegep.comiss.test_commission_regressions import (
    USERS,
    cleanup_committed,
    commission,
    mission,
    wait_for_database_lock,
)
from tests.concorrencia import encerrar
from tests.factories import UserFactory

pytestmark = pytest.mark.anyio


async def _corpo(session, comiss_id, **mudancas):
    c = await session.scalar(
        select(Comissionamento)
        .where(Comissionamento.id == comiss_id)
        .execution_options(populate_existing=True)
    )
    corpo = ComissSchema.model_validate(c).model_dump(mode='json')
    return {**corpo, **mudancas}


async def _dobrar_diaria(client, session, token_sistema, missao_id):
    diaria = await _diaria_de(session, missao_id)
    r = await client.put(
        f'/admin/diarias/valores/{diaria.id}',
        headers=auth(token_sistema),
        json={'valor': float(diaria.valor * 2)},
    )
    assert r.status_code == HTTPStatus.OK, r.text


async def _reabrir(client, session, token, comiss_id):
    return await client.put(
        f'/cegep/comiss/{comiss_id}',
        json=await _corpo(session, comiss_id, status='aberto'),
        headers=auth(token),
    )


async def test_reabrir_recalcula_a_missao_com_a_tarifa_nova(
    client, session, token_sistema, token, users
):
    comiss_id, congelada, _ = await _cenario_congelado(
        session, users, 9905, 9906
    )
    a, _ = users
    antes = await _custos(session, congelada)
    total_antes = Decimal(antes['totais']['cp|c']['total'])
    await _dobrar_diaria(client, session, token_sistema, congelada)
    assert await _custos(session, congelada) == antes  # congelada intacta

    r = await _reabrir(client, session, token, comiss_id)

    assert r.status_code == HTTPStatus.OK, r.text
    depois = await _custos(session, congelada)
    total_depois = Decimal(depois['totais']['cp|c']['total'])
    assert total_depois > total_antes
    assert depois['_meta']['origem'] == 'reabertura'
    (linha,) = await _historico(session, congelada)
    assert linha.origem == 'reabertura'
    assert linha.user_id == a.id
    assert linha.totais_antes['cp|c']['total'] == str(total_antes)
    assert linha.totais_depois['cp|c']['total'] == str(total_depois)

    detalhe = (
        await client.get(f'/cegep/comiss/{comiss_id}', headers=auth(token))
    ).json()['data']
    (missao,) = detalhe['missoes']
    assert missao['situacao_custo'] == 'ok'
    assert detalhe['cache_inconsistente'] is False
    assert detalhe['vals_comp'] == float(total_depois)
    cache = await _cache(session, comiss_id)
    assert cache['vals_comp'] == str(total_depois)

    r = await client.put(
        f'/cegep/comiss/{comiss_id}',
        json=await _corpo(
            session, comiss_id, status='fechado', data_fc=FIM.isoformat()
        ),
        headers=auth(token),
    )
    assert r.status_code == HTTPStatus.OK, r.text


async def test_reabrir_nao_toca_missao_coberta_por_outro_fechado(
    client, session, token_sistema, token, users
):
    a, b = users
    aid, bid = a.id, b.id
    comiss_a = await _comiss(session, aid, fechar=True)
    comiss_b = await _comiss(session, bid, fechar=True)
    mid = await _missao(
        session, 9910, INI, FECHAMENTO, [(aid, 'c'), (bid, 'c')]
    )
    antes = await _custos(session, mid)
    await _dobrar_diaria(client, session, token_sistema, mid)

    r = await _reabrir(client, session, token, comiss_a)

    assert r.status_code == HTTPStatus.OK, r.text
    assert await _custos(session, mid) == antes
    assert await _historico(session, mid) == []
    outro = await session.scalar(
        select(Comissionamento.status).where(Comissionamento.id == comiss_b)
    )
    assert outro == 'fechado'


async def test_reabrir_reagrega_o_aberto_de_outro_militar_da_missao(
    client, session, token_sistema, token, users
):
    a, b = users
    aid, bid = a.id, b.id
    comiss_a = await _comiss(session, aid, fechar=True)
    comiss_b = await _comiss(session, bid)
    mid = await _missao(session, 9911, INI, FIM, [(aid, 'c'), (bid, 'c')])
    antes = await _custos(session, mid)
    await _dobrar_diaria(client, session, token_sistema, mid)
    assert await _custos(session, mid) == antes
    cache_b = await _cache(session, comiss_b)
    assert Decimal(cache_b['vals_comp']) == Decimal(
        antes['totais']['cp|c']['total']
    )

    r = await _reabrir(client, session, token, comiss_a)

    assert r.status_code == HTTPStatus.OK, r.text
    novo = Decimal((await _custos(session, mid))['totais']['cp|c']['total'])
    assert novo > Decimal(antes['totais']['cp|c']['total'])
    assert (await _cache(session, comiss_b))['vals_comp'] == str(novo)
    assert (await _cache(session, comiss_a))['vals_comp'] == str(novo)


async def test_reabrir_sem_mudanca_de_tarifa_nao_grava_nada(
    client, session, token, users
):
    comiss_id, congelada, _ = await _cenario_congelado(
        session, users, 9912, 9913
    )
    antes = await _custos(session, congelada)

    r = await _reabrir(client, session, token, comiss_id)

    assert r.status_code == HTTPStatus.OK, r.text
    # Cálculo igual ao gravado: o cache nem é regravado (nem o instante).
    assert await _custos(session, congelada) == antes
    assert await _historico(session, congelada) == []


async def test_reabrir_com_missao_sem_valor_vigente_passa_e_avisa(
    client, session, token, users
):
    comiss_id, congelada, _ = await _cenario_congelado(
        session, users, 9914, 9915
    )
    antes = await _custos(session, congelada)
    diaria = await _diaria_de(session, congelada)
    diaria = await session.get(DiariaValor, diaria.id)
    diaria.data_inicio = diaria.data_inicio.replace(year=1990)
    diaria.data_fim = diaria.data_inicio.replace(year=1991)
    await session.flush()

    r = await _reabrir(client, session, token, comiss_id)

    assert r.status_code == HTTPStatus.OK, r.text
    message = r.json()['message']
    assert 'Comissionamento atualizado com sucesso' in message
    assert 'Missões que continuam sem valor vigente' in message
    assert '9914' in message
    assert await _custos(session, congelada) == antes
    assert await _historico(session, congelada) == []
    status = await session.scalar(
        select(Comissionamento.status).where(Comissionamento.id == comiss_id)
    )
    assert status == 'aberto'


async def test_reabrir_trava_missoes_antes_do_comissionamento(session):
    """Ordem global de locks: quem segura a missão e pede o comissionamento
    (qualquer escritor de missão) não deadlock com a reabertura, que espera
    a missão antes de tocar o comissionamento."""
    engine = session.bind.engine
    async with AsyncSession(engine, expire_on_commit=False) as setup:
        user = UserFactory()
        setup.add(user)
        await setup.flush()
        m = await mission(setup, [(user, 'cp', 'c')])
        c = await commission(setup, user, dias_cumprir=2)
        c.status = 'fechado'
        uid, mid, cid = user.id, m.id, c.id
        corpo = ComissSchema.model_validate(c).model_dump(mode='json')
        await setup.commit()
    try:
        async with (
            AsyncSession(engine, expire_on_commit=False) as a,
            AsyncSession(engine, expire_on_commit=False) as b,
            AsyncSession(engine) as observer,
        ):
            ub = await b.get(User, uid)
            payload = ComissSchema.model_validate({
                **corpo,
                'status': 'aberto',
            })
            await bloquear_missoes([mid], a)
            pid = await b.scalar(text('SELECT pg_backend_pid()'))
            holder = await a.scalar(text('SELECT pg_backend_pid()'))
            tasks = []
            try:
                tasks.append(
                    task := asyncio.create_task(
                        update_cmto(cid, b, ub, '11gt', payload)
                    )
                )
                try:
                    await wait_for_database_lock(
                        observer,
                        pid,
                        task,
                        holder,
                        advisory=(NAMESPACE_LOCK_MISSAO, mid),
                    )
                    # Se a reabertura já tivesse o comissionamento, este lock
                    # fecharia um ciclo.
                    async with asyncio.timeout(10):
                        await bloquear_comissionamentos([cid], a)
                finally:
                    await a.commit()
                await task
            finally:
                await encerrar(tasks)
        async with AsyncSession(engine) as check:
            assert (
                await check.scalar(
                    select(Comissionamento.status).where(
                        Comissionamento.id == cid
                    )
                )
                == 'aberto'
            )
    finally:
        async with AsyncSession(engine) as cleanup:
            await cleanup_committed(cleanup, [uid])


async def _reabrir_preso_no_militar(engine, uid, cid, corpo, durante):
    """`update_cmto` até esperar o lock do militar, depois de ler e travar.

    A segura `bloquear_militar_comiss`; B (o `update_cmto`) já leu o estado
    sem lock e travou as missões, e espera. `durante(a, nova)` mexe no banco
    nessa janela e A solta o lock. Devolve a exceção da B (que tem de ser
    uma `HTTPException`); a transação da B é revertida.
    """
    async with (
        AsyncSession(engine, expire_on_commit=False) as a,
        AsyncSession(engine, expire_on_commit=False) as b,
        AsyncSession(engine, expire_on_commit=False) as nova,
        AsyncSession(engine) as observer,
    ):
        ub = await b.get(User, uid)
        payload = ComissSchema.model_validate(corpo)
        await bloquear_militar_comiss(uid, a)
        pid = await b.scalar(text('SELECT pg_backend_pid()'))
        holder = await a.scalar(text('SELECT pg_backend_pid()'))
        tasks = []
        try:
            tasks.append(
                task := asyncio.create_task(
                    update_cmto(cid, b, ub, '11gt', payload)
                )
            )
            try:
                await wait_for_database_lock(
                    observer, pid, task, holder, tabela=USERS
                )
                await durante(a, nova)
            finally:
                await a.rollback()
            with pytest.raises(HTTPException) as raised:
                await task
        finally:
            await encerrar(tasks)
        await b.rollback()
    return raised.value


async def test_reabrir_409_se_missoes_do_periodo_cresceram(session):
    """A reabertura trava as missões que leu; missão nova do período
    confirmada enquanto esperava não está travada (409, nada muda)."""
    engine = session.bind.engine
    async with AsyncSession(engine, expire_on_commit=False) as setup:
        user = UserFactory()
        setup.add(user)
        await setup.flush()
        await mission(setup, [(user, 'cp', 'c')])
        c = await commission(setup, user, dias_cumprir=2, status='fechado')
        uid, cid = user.id, c.id
        corpo = ComissSchema.model_validate(c).model_dump(mode='json')
        await setup.commit()
    try:

        async def durante(a, nova):
            unova = await nova.get(User, uid)
            await mission(nova, [(unova, 'cp', 'c')], ini=date(2026, 10, 20))
            await nova.commit()

        erro = await _reabrir_preso_no_militar(
            engine, uid, cid, {**corpo, 'status': 'aberto'}, durante
        )

        assert erro.status_code == HTTPStatus.CONFLICT
        assert (
            erro.detail == 'O comissionamento foi alterado. Repita a operação.'
        )
        async with AsyncSession(engine) as check:
            assert (
                await check.scalar(
                    select(Comissionamento.status).where(
                        Comissionamento.id == cid
                    )
                )
                == 'fechado'
            )
    finally:
        async with AsyncSession(engine) as cleanup:
            await cleanup_committed(cleanup, [uid])


async def test_reabrir_409_se_fechado_por_outro_antes_do_lock(session):
    """A leitura sem lock viu o comissionamento aberto (a reabertura não
    foi prevista); outro o fechou antes do lock: 409, ainda fechado.

    Sem missões no período, de propósito: com missões, a condição das
    missões também daria 409 e o ramo `not reabre_previsto` não seria
    exercitado sozinho."""
    engine = session.bind.engine
    async with AsyncSession(engine, expire_on_commit=False) as setup:
        user = UserFactory()
        setup.add(user)
        await setup.flush()
        c = await commission(setup, user, dias_cumprir=2)
        uid, cid = user.id, c.id
        corpo = ComissSchema.model_validate(c).model_dump(mode='json')
        await setup.commit()
    try:

        async def durante(a, nova):
            await a.execute(
                update(Comissionamento)
                .where(Comissionamento.id == cid)
                .values(status='fechado')
            )
            await a.commit()

        erro = await _reabrir_preso_no_militar(
            engine, uid, cid, {**corpo, 'status': 'aberto'}, durante
        )

        assert erro.status_code == HTTPStatus.CONFLICT
        assert (
            erro.detail == 'O comissionamento foi alterado. Repita a operação.'
        )
        async with AsyncSession(engine) as check:
            assert (
                await check.scalar(
                    select(Comissionamento.status).where(
                        Comissionamento.id == cid
                    )
                )
                == 'fechado'
            )
    finally:
        async with AsyncSession(engine) as cleanup:
            await cleanup_committed(cleanup, [uid])


async def test_reabrir_409_se_comissionamentos_afetados_cresceram(session):
    """Sem missão nova, mas outro militar da mesma missão ganhou um
    comissionamento durante a espera: o conjunto travado ficou curto."""
    engine = session.bind.engine
    async with AsyncSession(engine, expire_on_commit=False) as setup:
        user, outro = UserFactory(), UserFactory()
        setup.add_all([user, outro])
        await setup.flush()
        await mission(setup, [(user, 'cp', 'c'), (outro, 'cb', 'c')])
        c = await commission(setup, user, dias_cumprir=2, status='fechado')
        uid, oid, cid = user.id, outro.id, c.id
        corpo = ComissSchema.model_validate(c).model_dump(mode='json')
        await setup.commit()
    try:

        async def durante(a, nova):
            uoutro = await nova.get(User, oid)
            await commission(nova, uoutro, dias_cumprir=2)
            await nova.commit()

        erro = await _reabrir_preso_no_militar(
            engine, uid, cid, {**corpo, 'status': 'aberto'}, durante
        )

        assert erro.status_code == HTTPStatus.CONFLICT
        assert (
            erro.detail == 'O comissionamento foi alterado. Repita a operação.'
        )
        async with AsyncSession(engine) as check:
            assert (
                await check.scalar(
                    select(Comissionamento.status).where(
                        Comissionamento.id == cid
                    )
                )
                == 'fechado'
            )
    finally:
        async with AsyncSession(engine) as cleanup:
            await cleanup_committed(cleanup, [uid, oid])
