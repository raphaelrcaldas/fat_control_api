"""Regressões da auditoria CEGEP de 2026-10-03, em PostgreSQL efêmero."""

import asyncio
from copy import deepcopy
from datetime import date, datetime, time

import pytest
from fastapi import HTTPException
from sqlalchemy import delete, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from fcontrol_api.models.cegep.comiss import Comissionamento
from fcontrol_api.models.cegep.custos import CustoHistorico
from fcontrol_api.models.cegep.missoes import FragMis, UserFrag
from fcontrol_api.models.security.logs import UserActionLog
from fcontrol_api.models.shared.users import User
from fcontrol_api.routers.cegep.comiss import (
    create_cmto,
    delete_cmto,
    update_cmto,
)
from fcontrol_api.schemas.cegep.comiss import ComissSchema
from fcontrol_api.services.comis import (
    bloquear_comissionamentos,
    bloquear_militar_comiss,
    recalcular_cache_comiss,
    recalcular_cache_de,
)
from fcontrol_api.services.custos import carregar_caches_custo
from fcontrol_api.services.missao import (
    NAMESPACE_LOCK_MISSAO,
    aplicar_custos_missao,
    avaliar_missao,
    bloquear_missoes,
)
from tests.concorrencia import aguardar_lock, encerrar
from tests.factories import (
    ComissFactory,
    FragMisFactory,
    PernoiteFragFactory,
    UserFactory,
    UserFragFactory,
)

pytestmark = pytest.mark.anyio


def auth(token):
    return {'Authorization': f'Bearer {token}'}


async def reload_mission(session, mid):
    return await session.scalar(
        select(FragMis)
        .where(FragMis.id == mid)
        .options(
            selectinload(FragMis.users),
            selectinload(FragMis.pernoites),
            selectinload(FragMis.etiquetas),
        )
        .execution_options(populate_existing=True)
    )


async def mission(session, entries, ini=date(2026, 10, 10)):
    fim = ini.replace(day=ini.day + 2)
    m = FragMisFactory(
        afast=datetime.combine(ini, time(8)),
        regres=datetime.combine(fim, time(18)),
        acrec_desloc=False,
        indenizavel=True,
    )
    session.add(m)
    await session.flush()
    p = PernoiteFragFactory(frag_id=m.id, data_ini=ini, data_fim=fim)
    ufs = [
        UserFragFactory(frag_id=m.id, user_id=u.id, p_g=pg, sit=sit)
        for u, pg, sit in entries
    ]
    session.add_all([p, *ufs])
    await session.flush()
    aplicar_custos_missao(m, ufs, [p], await carregar_caches_custo(session))
    await session.flush()
    return await reload_mission(session, m.id)


async def commission(session, user, **overrides):
    c = ComissFactory(
        user_id=user.id,
        data_ab=date(2026, 10, 1),
        data_fc=date(2026, 10, 31),
        **overrides,
    )
    session.add(c)
    await session.flush()
    return c


@pytest.mark.parametrize('dias_cumprir', [None, 0])
async def test_financial_target_not_rounded_for_closure(
    client, session, users, token, dias_cumprir
):
    u, _ = users
    m = await mission(session, [(u, 'cp', 'c')])
    c = await commission(
        session,
        u,
        dias_cumprir=dias_cumprir,
        valor_aj_ab=425.15,
        valor_aj_fc=425.15,
    )
    body = ComissSchema.model_validate(c).model_dump(mode='json')
    body.update(status='fechado', data_fc=m.regres.date().isoformat())
    r = await client.put(
        f'/cegep/comiss/{c.id}', json=body, headers=auth(token)
    )
    assert r.status_code == 400, r.text
    # A meta de R$ 425,15 por lado não é arredondada: faltam R$ 0,30.
    assert 'faltam R$ 0,30' in r.json()['message']


async def test_valid_unpaid_mission_does_not_block_completed_commission(
    client, session, users, token
):
    user, _ = users
    await mission(session, [(user, 'cp', 'c')])
    unpaid = FragMisFactory(
        afast=datetime(2026, 10, 13, 8),
        regres=datetime(2026, 10, 14, 16),
        acrec_desloc=False,
    )
    session.add(unpaid)
    await session.flush()
    participant = UserFragFactory(
        frag_id=unpaid.id, user_id=user.id, p_g='cp', sit='c'
    )
    session.add(participant)
    await session.flush()
    aplicar_custos_missao(
        unpaid, [participant], [], await carregar_caches_custo(session)
    )
    c = await commission(session, user, dias_cumprir=2)
    body = ComissSchema.model_validate(c).model_dump(mode='json')
    body.update(status='fechado', data_fc=unpaid.regres.date().isoformat())
    r = await client.put(
        f'/cegep/comiss/{c.id}', json=body, headers=auth(token)
    )
    assert r.status_code == 200, r.text
    await session.refresh(c)
    assert c.cache_calc['missoes_count'] == 2
    assert c.cache_calc['cache_inconsistente'] is False


@pytest.mark.parametrize('damage', ['totals', 'pernoite'])
async def test_missing_cost_key_signals_all_readers_and_blocks_closure(
    client, session, users, token, damage
):
    u, _ = users
    m = await mission(session, [(u, 'cp', 'c')])
    damaged = deepcopy(m.custos)
    if damage == 'totals':
        damaged['totais'] = {}
    else:
        del damaged['pernoites'][str(m.pernoites[0].id)]
    m.custos = damaged
    c = await commission(session, u, dias_cumprir=2)
    await recalcular_cache_de(c, session)
    for route in ('/cegep/comiss/', '/cegep/comiss/summary?ano=2026'):
        r = await client.get(route, headers=auth(token))
        data = r.json()['data']
        items = data if isinstance(data, list) else data['comissionamentos']
        item = next(x for x in items if x['id'] == c.id)
        assert item['cache_inconsistente'] is True
    r = await client.get(f'/cegep/comiss/{c.id}', headers=auth(token))
    assert r.json()['data']['cache_inconsistente'] is True
    body = ComissSchema.model_validate(c).model_dump(mode='json')
    body.update(status='fechado', data_fc=m.regres.date().isoformat())
    r = await client.put(
        f'/cegep/comiss/{c.id}', json=body, headers=auth(token)
    )
    assert r.status_code == 400, r.text
    # A completude também falha (0%); o assert é a recusa pelo custo.
    assert 'custo estrutura_invalida' in r.json()['message']


async def test_hash_drift_blocks_closure_without_recalculating_source(
    client, session, users, token
):
    u, _ = users
    m = await mission(session, [(u, 'cp', 'c')])
    old_costs = deepcopy(m.custos)
    m.acrec_desloc = True
    c = await commission(session, u, dias_cumprir=2)
    body = ComissSchema.model_validate(c).model_dump(mode='json')
    body.update(status='fechado', data_fc=m.regres.date().isoformat())
    r = await client.put(
        f'/cegep/comiss/{c.id}', json=body, headers=auth(token)
    )
    assert r.status_code == 400, r.text
    assert 'custo dados_alterados' in r.json()['message']
    assert m.custos == old_costs


@pytest.mark.parametrize('field', ['mission', 'pernoite'])
async def test_hash_drift_signals_aggregated_readers(
    client, session, users, token, field
):
    u, _ = users
    m = await mission(session, [(u, 'cp', 'c')])
    old_costs = deepcopy(m.custos)
    if field == 'mission':
        m.acrec_desloc = True
    else:
        m.pernoites[0].meia_diaria = True
    c = await commission(session, u)
    await recalcular_cache_de(c, session)
    assert m.custos == old_costs
    for route in ('/cegep/comiss/', '/cegep/comiss/summary?ano=2026'):
        r = await client.get(route, headers=auth(token))
        data = r.json()['data']
        items = data if isinstance(data, list) else data['comissionamentos']
        item = next(x for x in items if x['id'] == c.id)
        assert item['cache_inconsistente'] is True


@pytest.mark.parametrize('sit', ['d', 'g', 'c'])
async def test_delete_preserves_all_other_participants_and_refreshes_costs(
    client, session, users, token, sit
):
    u, other = users
    m = await mission(session, [(u, 'cb', 'c'), (other, 'cp', sit)])
    c = await commission(session, u)
    survivor = None
    if sit == 'c':
        survivor = await commission(session, other)
        await recalcular_cache_de(survivor, session)
    mid = m.id
    session.expire(m, ['users'])
    r = await client.delete(
        f'/cegep/comiss/{c.id}?confirm=true', headers=auth(token)
    )
    assert r.status_code == 200, r.text
    m = await reload_mission(session, mid)
    assert m is not None
    assert [(uf.user_id, uf.sit) for uf in m.users] == [(other.id, sit)]
    assert (await avaliar_missao(m, session)).situacao == 'ok'
    assert 'cb|c' not in m.custos['totais']
    if survivor:
        r = await client.get(
            f'/cegep/comiss/{survivor.id}', headers=auth(token)
        )
        assert r.json()['data']['cache_inconsistente'] is False
        assert r.json()['data']['vals_comp'] == 850


async def test_delete_orphan_removes_mission_and_children(
    client, session, users, token
):
    u, _ = users
    m = await mission(session, [(u, 'cp', 'c')])
    c = await commission(session, u)
    mid = m.id
    session.expire(m, ['users'])
    r = await client.delete(
        f'/cegep/comiss/{c.id}?confirm=true', headers=auth(token)
    )
    assert r.status_code == 200, r.text
    assert await reload_mission(session, mid) is None
    assert not await session.scalar(
        select(UserFrag.id).where(UserFrag.frag_id == mid)
    )


@pytest.mark.parametrize(
    ('change', 'trecho'),
    [
        ('user_id', 'titular do comissionamento não pode ser alterado'),
        ('id', 'ID do payload diverge'),
    ],
    ids=['user_id', 'id'],
)
async def test_update_rejects_identity_change(
    client, session, users, token, change, trecho
):
    u, other = users
    c = await commission(session, u)
    body = ComissSchema.model_validate(c).model_dump(mode='json')
    body[change] = other.id if change == 'user_id' else c.id + 100
    r = await client.put(
        f'/cegep/comiss/{c.id}', json=body, headers=auth(token)
    )
    assert r.status_code == 400, r.text
    assert trecho in r.json()['message']


@pytest.mark.parametrize(
    'changes',
    [
        {'valor_aj_ab': -100},
        {'valor_aj_ab': 0.005},
        {'valor_aj_fc': 0.005},
        {'valor_aj_ab': 'NaN'},
        {'valor_aj_ab': 'Infinity'},
        {'qtd_aj_ab': -1},
        {'qtd_aj_fc': -1},
        {'dias_cumprir': -1},
        {'data_ab': '2026-11-01', 'data_fc': '2026-10-01'},
    ],
)
async def test_write_rejects_invalid_input(client, users, token, changes):
    u, _ = users
    draft = ComissFactory(user_id=u.id)
    body = ComissSchema.model_validate(draft).model_dump(mode='json')
    body.pop('id')
    body.update(changes)
    r = await client.post('/cegep/comiss/', json=body, headers=auth(token))
    assert r.status_code == 422, r.text


async def test_legacy_invalid_record_remains_readable(
    client, session, users, token
):
    u, _ = users
    c = await commission(session, u, valor_aj_ab=-100, dias_cumprir=-1)
    c.data_fc = date(2026, 9, 30)
    await session.flush()
    for route in (
        '/cegep/comiss/',
        f'/cegep/comiss/{c.id}',
        '/cegep/comiss/summary?ano=2026',
    ):
        r = await client.get(route, headers=auth(token))
        assert r.status_code == 200, r.text


@pytest.mark.parametrize(
    ('status', 'trecho'),
    [
        ('aberto', 'Já existe um comissionamento aberto'),
        ('fechado', 'Comissionamento em conflito de datas'),
    ],
    ids=['aberto', 'fechado'],
)
async def test_global_benefit_conflict_hides_other_org_details(
    client, session, users, token, status, trecho
):
    u, _ = users
    c = await commission(session, u, uae='1gt', status=status)
    body = ComissSchema.model_validate(c).model_dump(mode='json')
    body.pop('id')
    body['status'] = 'aberto'
    r = await client.post('/cegep/comiss/', json=body, headers=auth(token))
    assert r.status_code == 400, r.text
    assert r.json()['message'].startswith(trecho)
    assert '1gt' not in r.text
    assert c.doc_prop not in r.text


@pytest.mark.parametrize(
    ('operation', 'trecho'),
    [
        ('reopen', 'Já existe um comissionamento aberto'),
        ('period', 'Comissionamento em conflito de datas'),
    ],
    ids=['reopen', 'period'],
)
async def test_global_benefit_conflict_also_blocks_update(
    client, session, users, token, operation, trecho
):
    u, _ = users
    local = await commission(
        session, u, status='fechado' if operation == 'reopen' else 'aberto'
    )
    remote = ComissFactory(
        user_id=u.id,
        uae='1gt',
        status='aberto' if operation == 'reopen' else 'fechado',
        data_ab=date(2026, 11, 1),
        data_fc=date(2026, 11, 30),
    )
    session.add(remote)
    await session.flush()
    body = ComissSchema.model_validate(local).model_dump(mode='json')
    body['status'] = 'aberto'
    if operation == 'period':
        body['data_fc'] = '2026-11-30'
    r = await client.put(
        f'/cegep/comiss/{local.id}', json=body, headers=auth(token)
    )
    assert r.status_code == 400, r.text
    assert r.json()['message'].startswith(trecho)
    assert '1gt' not in r.text
    assert remote.doc_prop not in r.text


COMISS = Comissionamento.__table__.fullname
USERS = User.__table__.fullname


async def wait_for_database_lock(observer, pid, task, holder, **recurso):
    """`pid` espera `holder` no recurso pedido (ver `aguardar_lock`).

    Na falha, cancela a tarefa antes do assert: uma tarefa órfã mantém a
    transação aberta e o `cleanup_committed` do teste espera por ela.
    """
    if not await aguardar_lock(
        observer, task, pid=pid, bloqueador=holder, **recurso
    ):
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        pytest.fail('A segunda transação não esperou o lock esperado')


async def cleanup_committed(session, user_ids):
    """Remove só os dados confirmados pelas sessões de concorrência."""
    missions = (
        (
            await session.scalars(
                select(FragMis)
                .join(UserFrag, UserFrag.frag_id == FragMis.id)
                .where(UserFrag.user_id.in_(user_ids))
                .options(selectinload(FragMis.users))
            )
        )
        .unique()
        .all()
    )
    await session.execute(
        delete(CustoHistorico).where(
            or_(
                CustoHistorico.user_id.in_(user_ids),
                CustoHistorico.missao_id.in_([m.id for m in missions]),
            )
        )
    )
    for m in missions:
        await session.delete(m)
    await session.execute(
        delete(UserActionLog).where(UserActionLog.user_id.in_(user_ids))
    )
    await session.execute(
        delete(Comissionamento).where(Comissionamento.user_id.in_(user_ids))
    )
    await session.execute(delete(User).where(User.id.in_(user_ids)))
    await session.commit()


async def test_preloaded_refresh_after_lock_preserves_pending_fields(session):
    engine = session.bind.engine
    async with AsyncSession(engine, expire_on_commit=False) as setup:
        user = UserFactory()
        setup.add(user)
        await setup.flush()
        c = await commission(setup, user)
        await mission(setup, [(user, 'cp', 'c')])
        cid, uid = c.id, user.id
        await setup.commit()
    try:
        async with (
            AsyncSession(engine, expire_on_commit=False) as a,
            AsyncSession(engine, expire_on_commit=False) as b,
            AsyncSession(engine) as observer,
        ):
            ca = await a.get(Comissionamento, cid)
            cb = await b.get(Comissionamento, cid)
            await bloquear_comissionamentos([cid], a)
            ca.data_fc = date(2026, 10, 5)
            ca.dias_cumprir = 10
            await a.flush()
            pid = await b.scalar(text('SELECT pg_backend_pid()'))
            holder = await a.scalar(text('SELECT pg_backend_pid()'))
            cb.doc_aut = 'PENDING'
            tasks = []
            try:
                tasks.append(
                    task := asyncio.create_task(recalcular_cache_de(cb, b))
                )
                try:
                    await wait_for_database_lock(
                        observer, pid, task, holder, tabela=COMISS
                    )
                finally:
                    await a.commit()
                await task
                await b.commit()
            finally:
                await encerrar(tasks)
        async with AsyncSession(engine) as check:
            stored = await check.get(Comissionamento, cid)
            assert stored.data_fc == date(2026, 10, 5)
            assert stored.dias_cumprir == 10
            assert stored.doc_aut == 'PENDING'
            assert stored.cache_calc['missoes_count'] == 0
            assert stored.cache_calc['completude'] == 0
    finally:
        async with AsyncSession(engine) as cleanup:
            await cleanup_committed(cleanup, [uid])


@pytest.mark.parametrize('sit', ['d', 'g'])
async def test_concurrent_deletions_reload_surviving_participants(
    session, sit
):
    engine = session.bind.engine
    async with AsyncSession(engine, expire_on_commit=False) as setup:
        users = [UserFactory() for _ in range(3)]
        setup.add_all(users)
        await setup.flush()
        m = await mission(
            setup,
            [
                (users[0], 'cb', 'c'),
                (users[1], 'cp', 'c'),
                (users[2], '2t', sit),
            ],
        )
        ca = await commission(setup, users[0])
        cb = await commission(setup, users[1])
        ids, mid = [ca.id, cb.id], m.id
        uids = [u.id for u in users]
        await setup.commit()
    try:
        async with (
            AsyncSession(engine, expire_on_commit=False) as a,
            AsyncSession(engine, expire_on_commit=False) as b,
            AsyncSession(engine) as observer,
        ):
            ua = await a.get(User, uids[0])
            ub = await b.get(User, uids[1])
            await bloquear_missoes([mid], a)
            pid = await b.scalar(text('SELECT pg_backend_pid()'))
            holder = await a.scalar(text('SELECT pg_backend_pid()'))
            tasks = []
            try:
                tasks.append(
                    task := asyncio.create_task(
                        delete_cmto(ids[1], b, '11gt', ub, True)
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
                finally:
                    await delete_cmto(ids[0], a, '11gt', ua, True)
                await task
            finally:
                await encerrar(tasks)
        async with AsyncSession(engine) as check:
            stored = await reload_mission(check, mid)
            assert [(u.user_id, u.sit) for u in stored.users] == [
                (uids[2], sit)
            ]
            assert (await avaliar_missao(stored, check)).situacao == 'ok'
            assert set(stored.custos['totais']) == {f'2t|{sit}'}
    finally:
        async with AsyncSession(engine) as cleanup:
            await cleanup_committed(cleanup, uids)


@pytest.mark.parametrize('preloaded', [True, False])
async def test_concurrent_aggregation_serializes_before_read(
    session, preloaded
):
    engine = session.bind.engine
    async with AsyncSession(engine, expire_on_commit=False) as setup:
        user = UserFactory()
        setup.add(user)
        await setup.flush()
        c = await commission(setup, user)
        cid, uid = c.id, user.id
        await setup.commit()
    try:
        async with (
            AsyncSession(engine, expire_on_commit=False) as a,
            AsyncSession(engine, expire_on_commit=False) as b,
            AsyncSession(engine) as observer,
        ):
            ca = await a.get(Comissionamento, cid)
            cb = await b.get(Comissionamento, cid)
            ua = await a.get(type(user), uid)
            ub = await b.get(type(user), uid)
            await mission(a, [(ua, 'cp', 'c')])
            await mission(b, [(ub, 'cp', 'c')], ini=date(2026, 10, 20))
            await recalcular_cache_de(ca, a)
            pid = await b.scalar(text('SELECT pg_backend_pid()'))
            holder = await a.scalar(text('SELECT pg_backend_pid()'))

            async def recalculate_b():
                if preloaded:
                    await recalcular_cache_de(cb, b)
                else:
                    await recalcular_cache_comiss(cid, b)
                await b.commit()

            tasks = []
            try:
                tasks.append(task := asyncio.create_task(recalculate_b()))
                try:
                    await wait_for_database_lock(
                        observer, pid, task, holder, tabela=COMISS
                    )
                finally:
                    await a.commit()
                await task
            finally:
                await encerrar(tasks)
        async with AsyncSession(engine) as check:
            stored = await check.get(Comissionamento, cid)
            assert stored.cache_calc['missoes_count'] == 2
            assert stored.cache_calc['vals_comp'] == '1700.00'
    finally:
        async with AsyncSession(engine) as cleanup:
            await cleanup_committed(cleanup, [uid])


async def test_concurrent_creations_share_global_user_lock(session):
    """Duas criações do mesmo militar em organizações diferentes.

    As duas passam pelo `create_cmto`: a primeira segura o commit depois de
    pegar o lock do militar (o de produção, `bloquear_militar_comiss`); a
    segunda precisa esperar esse lock de linha em `users` e, ao seguir,
    enxergar o comissionamento confirmado.
    """
    engine = session.bind.engine
    async with AsyncSession(engine, expire_on_commit=False) as setup:
        user = UserFactory()
        setup.add(user)
        await setup.commit()
        uid = user.id
    try:
        async with (
            AsyncSession(engine, expire_on_commit=False) as a,
            AsyncSession(engine, expire_on_commit=False) as b,
            AsyncSession(engine) as observer,
        ):
            ua = await a.get(User, uid)
            ub = await b.get(User, uid)
            body_a = ComissSchema.model_validate(
                ComissFactory(user_id=uid, uae='1gt')
            )
            body_b = ComissSchema.model_validate(ComissFactory(user_id=uid))
            holder = await a.scalar(text('SELECT pg_backend_pid()'))
            pid = await b.scalar(text('SELECT pg_backend_pid()'))
            chegou, liberar = asyncio.Event(), asyncio.Event()
            commit_original = a.commit

            async def commit_retido():
                chegou.set()
                await liberar.wait()
                await commit_original()

            a.commit = commit_retido
            tasks = []
            try:
                tasks.append(
                    first := asyncio.create_task(
                        create_cmto(a, ua, '1gt', body_a)
                    )
                )
                try:
                    async with asyncio.timeout(10):
                        await chegou.wait()
                    tasks.append(
                        second := asyncio.create_task(
                            create_cmto(b, ub, '11gt', body_b)
                        )
                    )
                    await wait_for_database_lock(
                        observer, pid, second, holder, tabela=USERS
                    )
                finally:
                    liberar.set()
                    await first
                    await asyncio.gather(*tasks[1:], return_exceptions=True)
            finally:
                await encerrar(tasks)
            with pytest.raises(HTTPException) as raised:
                await second
            assert raised.value.status_code == 400
            assert raised.value.detail == (
                'Já existe um comissionamento aberto para este usuário.'
            )
            await b.rollback()
    finally:
        async with AsyncSession(engine) as cleanup:
            await cleanup_committed(cleanup, [uid])


async def test_user_benefit_lock_allows_mission_foreign_key_insert(session):
    engine = session.bind.engine
    async with AsyncSession(engine, expire_on_commit=False) as setup:
        user = UserFactory()
        setup.add(user)
        await setup.commit()
        uid = user.id
    try:
        async with (
            AsyncSession(engine, expire_on_commit=False) as a,
            AsyncSession(engine, expire_on_commit=False) as b,
        ):
            user = await b.get(User, uid)
            await bloquear_militar_comiss(uid, a)
            # A FK de UserFrag toma KEY SHARE: isso não pode esperar o
            # lock que serializa benefícios, sob risco de ciclo com Comiss.
            inserted = await asyncio.wait_for(
                mission(b, [(user, 'cp', 'c')]), timeout=3
            )
            assert inserted.users[0].user_id == uid
            await b.rollback()
            await a.rollback()
    finally:
        async with AsyncSession(engine) as cleanup:
            await cleanup_committed(cleanup, [uid])


async def test_preloaded_update_after_concurrent_delete_returns_not_found(
    session,
):
    engine = session.bind.engine
    async with AsyncSession(engine, expire_on_commit=False) as setup:
        user = UserFactory()
        setup.add(user)
        await setup.flush()
        c = await commission(setup, user)
        uid, cid = user.id, c.id
        body = ComissSchema.model_validate(c)
        body.doc_aut = 'UPDATED'
        await setup.commit()
    try:
        async with (
            AsyncSession(engine, expire_on_commit=False) as a,
            AsyncSession(engine, expire_on_commit=False) as b,
            AsyncSession(engine) as observer,
        ):
            ua = await a.get(User, uid)
            ub = await b.get(User, uid)
            await bloquear_militar_comiss(uid, a)
            pid = await b.scalar(text('SELECT pg_backend_pid()'))
            holder = await a.scalar(text('SELECT pg_backend_pid()'))
            tasks = []
            try:
                tasks.append(
                    task := asyncio.create_task(
                        update_cmto(cid, b, ub, '11gt', body)
                    )
                )
                try:
                    await wait_for_database_lock(
                        observer, pid, task, holder, tabela=USERS
                    )
                finally:
                    await delete_cmto(cid, a, '11gt', ua, True)
                with pytest.raises(HTTPException) as raised:
                    await task
            finally:
                await encerrar(tasks)
            assert raised.value.status_code == 404
            await b.rollback()
    finally:
        async with AsyncSession(engine) as cleanup:
            await cleanup_committed(cleanup, [uid])
