"""Regressões de cobertura, referências e leitura financeira CEGEP."""

import asyncio
from copy import deepcopy
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from http import HTTPStatus

import pytest
from fastapi import HTTPException
from sqlalchemy import delete, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from fcontrol_api.models.cegep.comiss import Comissionamento
from fcontrol_api.models.cegep.custos import CustoHistorico
from fcontrol_api.models.cegep.diarias import DiariaValor
from fcontrol_api.models.cegep.missoes import (
    FragEtiqueta,
    FragMis,
    PernoiteFrag,
    UserFrag,
)
from fcontrol_api.models.security.logs import UserActionLog
from fcontrol_api.models.shared.posto_grad import Soldo
from fcontrol_api.models.shared.users import User
from fcontrol_api.routers.admin.diarias import (
    create_diaria_valor,
    update_diaria_valor,
)
from fcontrol_api.routers.admin.soldos import create_soldo, update_soldo
from fcontrol_api.routers.cegep.missao import (
    create_or_update_missao,
    delete_fragmis,
)
from fcontrol_api.schemas.cegep.diaria import (
    DiariaValorCreate,
    DiariaValorUpdate,
)
from fcontrol_api.schemas.cegep.missoes import FragMisSchema
from fcontrol_api.schemas.cegep.soldo import SoldoCreate, SoldoUpdate
from fcontrol_api.schemas.users import UserPublic
from fcontrol_api.services.comis import (
    bloquear_comissionamentos,
    recalcular_cache_comiss,
)
from fcontrol_api.services.custos import carregar_caches_custo, custo_missao
from fcontrol_api.services.missao import (
    NAMESPACE_LOCK_MISSAO,
    NAMESPACE_LOCK_REFERENCIAS,
    aplicar_custos_missao,
    avaliar_missao,
    bloquear_referencias_custo,
    recalcular_custos_missoes,
)
from tests.concorrencia import aguardar_lock, encerrar, pid
from tests.factories import (
    ComissFactory,
    FragMisFactory,
    PernoiteFragFactory,
    UserFactory,
    UserFragFactory,
    UserPromoFactory,
)

pytestmark = pytest.mark.anyio


def headers(token):
    return {'Authorization': f'Bearer {token}'}


@pytest.fixture
async def isolated_concurrency(session):
    """Conexões reais exigem commits; remover só os dados deste teste."""
    engine = session.bind.engine
    user_ids, mission_ids = [], []
    async with AsyncSession(engine) as check:
        refs = {
            cls: [(r.id, r.valor) for r in await check.scalars(select(cls))]
            for cls in (DiariaValor, Soldo)
        }
    try:
        yield engine, user_ids, mission_ids
    finally:
        async with AsyncSession(engine) as cleanup:
            mission_ids.extend(
                await cleanup.scalars(
                    select(UserFrag.frag_id).where(
                        UserFrag.user_id.in_(user_ids)
                    )
                )
            )
            await cleanup.execute(
                delete(UserActionLog).where(
                    UserActionLog.user_id.in_(user_ids)
                )
            )
            await cleanup.execute(
                delete(CustoHistorico).where(
                    or_(
                        CustoHistorico.user_id.in_(user_ids),
                        CustoHistorico.missao_id.in_(mission_ids),
                    )
                )
            )
            for cls in (PernoiteFrag, UserFrag, FragEtiqueta):
                await cleanup.execute(
                    delete(cls).where(cls.frag_id.in_(mission_ids))
                )
            await cleanup.execute(
                delete(FragMis).where(FragMis.id.in_(mission_ids))
            )
            await cleanup.execute(
                delete(Comissionamento).where(
                    Comissionamento.user_id.in_(user_ids)
                )
            )
            await cleanup.execute(delete(User).where(User.id.in_(user_ids)))
            for cls, rows in refs.items():
                for rid, valor in rows:
                    ref = await cleanup.get(cls, rid)
                    ref.valor = valor
            await cleanup.commit()


async def materializar(session, entries, ini, fim, *, calcular=True):
    missao = FragMisFactory(
        afast=datetime.combine(ini, time(8)),
        regres=datetime.combine(fim, time(18)),
        acrec_desloc=False,
    )
    session.add(missao)
    await session.flush()
    pnt = PernoiteFragFactory(
        frag_id=missao.id,
        data_ini=ini,
        data_fim=fim,
        meia_diaria=False,
        acrec_desloc=False,
    )
    users = [
        UserFragFactory(frag_id=missao.id, user_id=u.id, p_g='cp', sit=sit)
        for u, sit in entries
    ]
    session.add_all([pnt, *users])
    await session.flush()
    if calcular:
        aplicar_custos_missao(
            missao, users, [pnt], await carregar_caches_custo(session)
        )
        await session.flush()
    return await recarregar(session, missao.id)


async def ler_custo(session, mis, p_g, sit):
    """Custo de um pg+sit como a tela o lê (cache v2 avaliado)."""
    return custo_missao(
        p_g,
        sit,
        FragMisSchema.model_validate(mis).model_dump(),
        await avaliar_missao(mis, session),
    )


async def recarregar(session, mid):
    return await session.scalar(
        select(FragMis)
        .where(FragMis.id == mid)
        .options(selectinload(FragMis.users), selectinload(FragMis.pernoites))
        .execution_options(populate_existing=True)
    )


@pytest.mark.parametrize(
    ('overlap', 'trecho'),
    [
        ('duplicate', 'Há pernoites duplicados'),
        ('strict', 'Há pernoites duplicados'),
        ('half_boundary', 'Meia diária em conflito'),
    ],
    ids=['duplicate', 'strict', 'half_boundary'],
)
async def test_rejects_duplicate_paid_coverage(
    client, token, missao_base_payload, overlap, trecho
):
    body = deepcopy(missao_base_payload)
    first = body['pernoites'][0]
    second = deepcopy(first)
    if overlap == 'strict':
        second['data_ini'] = (
            date.fromisoformat(first['data_ini']) + timedelta(days=1)
        ).isoformat()
    elif overlap == 'half_boundary':
        boundary = date.fromisoformat(first['data_ini']) + timedelta(days=2)
        first['data_fim'] = boundary.isoformat()
        first['meia_diaria'] = True
        second['data_ini'] = boundary.isoformat()
    body['pernoites'].append(second)
    response = await client.post(
        '/cegep/missoes/', json=body, headers=headers(token)
    )
    assert response.status_code == 400, response.text
    assert trecho in response.json()['message']


async def test_city_transition_without_half_daily_accepted(
    client, token, missao_base_payload
):
    body = deepcopy(missao_base_payload)
    first = body['pernoites'][0]
    second = deepcopy(first)
    boundary = date.fromisoformat(first['data_ini']) + timedelta(days=2)
    first['data_fim'] = boundary.isoformat()
    second['data_ini'] = boundary.isoformat()
    second['cidade_id'] = 3304557
    second['cidade'] = {
        'codigo': 3304557,
        'nome': 'Rio de Janeiro',
        'uf': 'RJ',
    }
    body['pernoites'].append(second)
    response = await client.post(
        '/cegep/missoes/', json=body, headers=headers(token)
    )
    assert response.status_code == 200, response.text


@pytest.mark.parametrize(
    ('hours', 'status', 'trecho'),
    [(7, 400, 'duração mínima de 8 horas'), (8, 200, None)],
    ids=['7-400', '8-200'],
)
async def test_minimum_eight_hours(
    client, token, missao_base_payload, hours, status, trecho
):
    body = deepcopy(missao_base_payload)
    ini = date.fromisoformat(body['pernoites'][0]['data_ini'])
    body['afast'] = datetime.combine(ini, time(8)).isoformat()
    body['regres'] = datetime.combine(ini, time(8 + hours)).isoformat()
    body['pernoites'][0]['data_fim'] = ini.isoformat()
    # Missão de uma data com `d` exige meia diária: o caso testa a duração.
    body['pernoites'][0]['meia_diaria'] = True
    response = await client.post(
        '/cegep/missoes/', json=body, headers=headers(token)
    )
    assert response.status_code == status, response.text
    if trecho:
        assert trecho in response.json()['message']


async def test_same_day_commission_without_daily_counts_zero(session, users):
    user, _ = users
    mis = await materializar(
        session, [(user, 'c')], date(2026, 10, 10), date(2026, 10, 10)
    )
    result = await ler_custo(session, mis, 'cp', 'c')
    assert result['dias'] == 0
    assert result['diarias'] == 0


async def test_quantities_are_individual_in_mixed_mission(session, users):
    user, other = users
    mis = await materializar(
        session,
        [(user, 'd'), (other, 'g')],
        date(2026, 10, 10),
        date(2026, 10, 12),
    )
    grat = await ler_custo(session, mis, 'cp', 'g')
    diaria = await ler_custo(session, mis, 'cp', 'd')
    assert (grat['dias'], grat['diarias']) == (3, 0)
    assert grat['pernoites'][0]['custo']['dias'] == 3
    assert (diaria['dias'], diaria['diarias']) == (2, 2)
    assert mis.custos['totais']['cp|d']['dias'] == 2


def espiar_commit(session, monkeypatch):
    """Lista que recebe um item a cada `commit` da sessão (o handler
    recusado não pode confirmar nada)."""
    commits = []
    original = session.commit

    async def commit_espiao():
        commits.append(1)
        await original()

    monkeypatch.setattr(session, 'commit', commit_espiao)
    return commits


async def test_soldo_gap_in_mixed_mission_is_refused(
    session, users, monkeypatch
):
    """Soldo que deixa a missão viva sem valor vigente é recusado (D6).

    Antes a lacuna gravava o cache da missão como inconsistente e a flag
    chegava ao comissionamento; agora a alteração não é aplicada e o
    comissionamento fica como estava.
    """
    user, other = users
    ini, fim = date(2026, 10, 10), date(2026, 10, 12)
    comiss = ComissFactory(
        user_id=user.id, data_ab=ini, data_fc=fim, dias_cumprir=2
    )
    session.add(comiss)
    await session.flush()
    await materializar(session, [(user, 'c'), (other, 'g')], ini, fim)
    await recalcular_cache_comiss(comiss.id, session)
    cache_antes = deepcopy(comiss.cache_calc)
    assert cache_antes['cache_inconsistente'] is False
    soldo = await session.scalar(
        select(Soldo).where(Soldo.pg == 'cp', Soldo.data_fim.is_(None))
    )
    soldo_id = soldo.id
    # O que o `get_session` faz quando o handler falha: reverter o que ele
    # havia gravado (a sessão do teste não pode dar rollback total).
    commits = espiar_commit(session, monkeypatch)
    savepoint = await session.begin_nested()
    with pytest.raises(HTTPException) as exc:
        await update_soldo(soldo_id, SoldoUpdate(data_fim=ini), session, user)
    assert exc.value.status_code == HTTPStatus.BAD_REQUEST
    assert exc.value.detail.startswith(
        'A alteração deixaria missões sem valor vigente:'
    )
    assert commits == []
    await savepoint.rollback()
    soldo = await session.get(Soldo, soldo_id)
    await session.refresh(soldo)
    assert soldo.data_fim is None
    await session.refresh(comiss)
    assert comiss.cache_calc == cache_antes


@pytest.mark.parametrize('kind', ['diaria', 'soldo'])
@pytest.mark.parametrize('action', ['shrink', 'create', 'reopen'])
async def test_reference_changes_recalculate_future_mission(
    session, users, kind, action, monkeypatch
):
    """Encurtar ou fechar a vigência que cobre a missão viva é recusado (400);
    reabrir uma vigência que volta a cobrir missão sem cache a calcula."""
    user, _ = users
    sit = 'g' if kind == 'soldo' else 'd'
    if kind == 'soldo':
        ref = await session.scalar(
            select(Soldo).where(Soldo.pg == 'cp', Soldo.data_fim.is_(None))
        )
    else:
        ref = await session.scalar(
            select(DiariaValor).where(
                DiariaValor.grupo_pg == 3,
                DiariaValor.grupo_cid == 1,
                DiariaValor.data_fim.is_(None),
            )
        )
    ref_id = ref.id
    if action == 'reopen':
        ref.data_fim = date(2030, 12, 31)
        await session.flush()
    # No `reopen` a missão já nasce sem valor vigente (falta pré-existente):
    # fica sem cache até a tarifa voltar a cobri-la.
    mis = await materializar(
        session,
        [(user, sit)],
        date(2032, 1, 1),
        date(2032, 1, 3),
        calcular=action != 'reopen',
    )
    mid = mis.id
    custos_antes = deepcopy(mis.custos)

    async def alterar():
        if kind == 'soldo':
            if action == 'create':
                await create_soldo(
                    SoldoCreate(
                        pg='cp',
                        valor=Decimal('10000'),
                        data_inicio=date(2029, 1, 1),
                        data_fim=date(2030, 12, 31),
                    ),
                    session,
                    user,
                )
            else:
                await update_soldo(
                    ref_id,
                    SoldoUpdate(
                        data_fim=None
                        if action == 'reopen'
                        else date(2030, 12, 31)
                    ),
                    session,
                    user,
                )
        elif action == 'create':
            await create_diaria_valor(
                DiariaValorCreate(
                    grupo_pg=3,
                    grupo_cid=1,
                    valor=Decimal('500'),
                    data_inicio=date(2029, 1, 1),
                    data_fim=date(2030, 12, 31),
                ),
                session,
                user,
            )
        else:
            await update_diaria_valor(
                ref_id,
                DiariaValorUpdate(
                    data_fim=None if action == 'reopen' else date(2030, 12, 31)
                ),
                session,
                user,
            )

    if action == 'reopen':
        await alterar()
        mis = await recarregar(session, mid)
        result = await ler_custo(session, mis, 'cp', sit)
        assert result['valor_total'] > 0
        assert result.get('custo_inconsistente', False) is False
        return
    commits = espiar_commit(session, monkeypatch)
    savepoint = await session.begin_nested()
    with pytest.raises(HTTPException) as exc:
        await alterar()
    assert exc.value.status_code == HTTPStatus.BAD_REQUEST
    assert exc.value.detail.startswith(
        'A alteração deixaria missões sem valor vigente:'
    )
    assert commits == []
    await savepoint.rollback()
    mis = await recarregar(session, mid)
    assert mis.custos == custos_antes


async def test_payment_reader_detects_hash_drift(
    client, session, users, token
):
    user, _ = users
    mis = await materializar(
        session, [(user, 'd')], date(2026, 10, 10), date(2026, 10, 12)
    )
    mis.pernoites[0].meia_diaria = True
    await session.flush()
    # Simulate the request's unloaded collection (the ORM uses noload).
    session.expire(mis, ['users'])
    response = await client.get(
        f'/cegep/financeiro/pgts?user_id={user.id}', headers=headers(token)
    )
    assert response.status_code == 200, response.text
    result = next(
        x for x in response.json()['data'] if x['missao']['id'] == mis.id
    )
    assert result['missao']['custo_inconsistente'] is True


@pytest.mark.parametrize(
    ('case', 'trecho'),
    [
        ('duplicate_day', 'Há pernoites duplicados'),
        ('half_boundary', 'Meia diária em conflito'),
    ],
    ids=['duplicate_day', 'half_boundary'],
)
async def test_simulation_rejects_duplicated_paid_coverage(
    client, token, case, trecho
):
    first = {
        'cidade_id': 3550308,
        'data_ini': '2026-10-10',
        'data_fim': '2026-10-10',
        'meia_diaria': True,
        'acrec_desloc': False,
    }
    second = deepcopy(first)
    if case == 'half_boundary':
        first['data_ini'] = '2026-10-08'
        second['data_fim'] = '2026-10-12'
        second['meia_diaria'] = False
    response = await client.post(
        '/cegep/missoes/simular',
        json={
            'acrec_desloc': False,
            'pernoites': [first, second],
            'combinacoes': [{'p_g': 'cp', 'sit': 'd', 'qtd': 1}],
        },
        headers=headers(token),
    )
    assert response.status_code == 400, response.text
    assert trecho in response.json()['message']


@pytest.mark.parametrize('action', ['update', 'delete', 'reference'])
async def test_mission_writes_wait_for_commission_before_locking_mission(
    isolated_concurrency, action
):
    """Fechamento pode ler/travar a missão enquanto a edição espera a comissão.

    Uma ordem inversa faria o fechamento aguardar a missão e a edição
    aguardar a comissão, causando deadlock. NOWAIT torna essa inversão
    determinística, sem depender do timeout de detecção do PostgreSQL.
    """
    engine, user_ids, mission_ids = isolated_concurrency
    async with AsyncSession(engine, expire_on_commit=False) as setup:
        user = UserFactory()
        setup.add(user)
        await setup.flush()
        setup.add(UserPromoFactory(user_id=user.id, p_g='cp'))
        user_ids.append(user.id)
        comiss = ComissFactory(
            user_id=user.id,
            data_ab=date(2026, 10, 1),
            data_fc=date(2026, 10, 31),
        )
        setup.add(comiss)
        missao = await materializar(
            setup, [(user, 'c')], date(2026, 10, 10), date(2026, 10, 12)
        )
        mid, cid, uid = missao.id, comiss.id, user.id
        mission_ids.append(mid)
        payload = FragMisSchema.model_validate(missao)
        payload.desc = 'Edição concorrente'
        await setup.commit()

    async with (
        AsyncSession(engine, expire_on_commit=False) as closing,
        AsyncSession(engine, expire_on_commit=False) as editing,
        AsyncSession(engine) as observer,
    ):
        await bloquear_comissionamentos([cid], closing)
        actor = await editing.get(type(user), uid)
        pid_editing, pid_closing = await pid(editing), await pid(closing)

        async def write_mission():
            if action == 'update':
                await create_or_update_missao(payload, editing, actor, '11gt')
            elif action == 'delete':
                await delete_fragmis(mid, editing, actor, '11gt')
            else:
                ref = await editing.scalar(
                    select(DiariaValor).where(
                        DiariaValor.grupo_pg == 3,
                        DiariaValor.grupo_cid == 1,
                        DiariaValor.data_fim.is_(None),
                    )
                )
                ref.valor += Decimal('1')
                await editing.flush()
                await recalcular_custos_missoes(
                    date(2026, 10, 10), date(2026, 10, 12), editing
                )
                await editing.commit()

        tasks = []
        try:
            tasks.append(task := asyncio.create_task(write_mission()))
            try:
                assert await aguardar_lock(
                    observer,
                    task,
                    pid=pid_editing,
                    bloqueador=pid_closing,
                    tabela=Comissionamento.__table__.fullname,
                ), 'Escrita não esperou a comissão'
                await closing.scalar(
                    select(FragMis.id)
                    .where(FragMis.id == mid)
                    .with_for_update(nowait=True)
                )
            finally:
                await closing.rollback()
                async with asyncio.timeout(15):
                    await task
        finally:
            await encerrar(tasks)

    async with AsyncSession(engine) as check:
        result = await check.get(FragMis, mid)
        if action == 'delete':
            assert result is None
        elif action == 'update':
            assert result.desc == 'Edição concorrente'
        else:
            assert result.custos['totais']['cp|c']['total'] == '852.00'
        assert await check.get(Comissionamento, cid) is not None


@pytest.mark.parametrize('action', ['update', 'delete', 'soldo'])
async def test_concurrent_writers_refresh_participants_after_wait(
    isolated_concurrency, action
):
    engine, user_ids, mission_ids = isolated_concurrency
    async with AsyncSession(engine, expire_on_commit=False) as setup:
        people = [UserFactory() for _ in range(4)]
        setup.add_all(people)
        await setup.flush()
        user_ids.extend(u.id for u in people)
        setup.add_all(UserPromoFactory(user_id=u.id, p_g='cp') for u in people)
        commissions = [
            ComissFactory(
                user_id=u.id,
                data_ab=date(2026, 10, 1),
                data_fc=date(2026, 10, 31),
            )
            for u in people[:3]
        ]
        setup.add_all(commissions)
        missao = await materializar(
            setup,
            [(people[0], 'c'), (people[3], 'g')],
            date(2026, 10, 10),
            date(2026, 10, 12),
        )
        mid = missao.id
        mission_ids.append(mid)
        original = FragMisSchema.model_validate(missao)
        middle, final = deepcopy(original), deepcopy(original)
        for payload, person in [(middle, people[1]), (final, people[2])]:
            await setup.refresh(person, ['posto', 'promocoes', 'antiguidade'])
            payload.users[0] = payload.users[0].model_copy(
                update={
                    'user_id': person.id,
                    'user': UserPublic.model_validate(person),
                }
            )
        middle.regres += timedelta(days=1)
        middle.pernoites[0].data_fim += timedelta(days=1)
        await setup.commit()
    async with (
        AsyncSession(engine, expire_on_commit=False) as first,
        AsyncSession(engine, expire_on_commit=False) as second,
        AsyncSession(engine) as observer,
    ):
        # Hold the exact protocol key before B reads inputs; the old
        # handlers ignored it and captured stale participants.
        await first.execute(
            text('SELECT pg_advisory_xact_lock(:namespace, :mid)'),
            {'namespace': NAMESPACE_LOCK_MISSAO, 'mid': mid},
        )
        await bloquear_comissionamentos([commissions[0].id], first)
        actor = await first.get(User, people[0].id)
        actor_b = await second.get(User, people[0].id)
        pid_first, pid_second = await pid(first), await pid(second)

        async def write_second():
            if action == 'update':
                await create_or_update_missao(final, second, actor_b, '11gt')
            elif action == 'delete':
                await delete_fragmis(mid, second, actor_b, '11gt')
            else:
                await recalcular_custos_missoes(
                    date(2026, 10, 10),
                    date(2026, 10, 12),
                    second,
                )
                await second.commit()

        tasks = []
        try:
            tasks.append(task := asyncio.create_task(write_second()))
            try:
                # O lock certo é o da missão, antes de ler os inputs; esperar
                # a comissão depois de lê-los também seria "alguma espera".
                assert await aguardar_lock(
                    observer,
                    task,
                    pid=pid_second,
                    bloqueador=pid_first,
                    advisory=(NAMESPACE_LOCK_MISSAO, mid),
                ), 'Escritor não serializou os inputs'
                await create_or_update_missao(middle, first, actor, '11gt')
            finally:
                await first.rollback()
                async with asyncio.timeout(15):
                    await task
        finally:
            await encerrar(tasks)
    async with AsyncSession(engine) as check:
        c2 = await check.get(Comissionamento, commissions[1].id)
        if action == 'soldo':
            result = await recarregar(check, mid)
            assert {u.user_id for u in result.users} == {
                people[1].id,
                people[3].id,
            }
            assert c2.cache_calc['missoes_count'] == 1
            assert (
                result.custos['totais']['cp|c']['total']
                == c2.cache_calc['vals_comp']
            )
        else:
            assert c2.cache_calc['missoes_count'] == 0


async def test_new_mission_waits_for_reference_update(isolated_concurrency):
    engine, user_ids, mission_ids = isolated_concurrency
    async with AsyncSession(engine, expire_on_commit=False) as setup:
        user = UserFactory()
        setup.add(user)
        await setup.flush()
        setup.add(UserPromoFactory(user_id=user.id, p_g='cp'))
        user_ids.append(user.id)
        old = await materializar(
            setup, [(user, 'd')], date(2026, 10, 10), date(2026, 10, 12)
        )
        mission_ids.append(old.id)
        payload = FragMisSchema.model_validate(old)
        payload.id = None
        payload.desc = 'Criada durante atualização de tarifa'
        payload.afast += timedelta(days=31)
        payload.regres += timedelta(days=31)
        payload.pernoites[0].data_ini += timedelta(days=31)
        payload.pernoites[0].data_fim += timedelta(days=31)
        await setup.commit()
    async with (
        AsyncSession(engine, expire_on_commit=False) as reference,
        AsyncSession(engine, expire_on_commit=False) as creating,
        AsyncSession(engine) as observer,
    ):
        await bloquear_referencias_custo(reference, exclusiva=True)
        ref = await reference.scalar(
            select(DiariaValor).where(
                DiariaValor.grupo_pg == 3,
                DiariaValor.grupo_cid == 1,
                DiariaValor.data_fim.is_(None),
            )
        )
        actor = await creating.get(User, user.id)
        pid_creating, pid_reference = await pid(creating), await pid(reference)
        tasks = []
        try:
            tasks.append(
                task := asyncio.create_task(
                    create_or_update_missao(payload, creating, actor, '11gt')
                )
            )
            try:
                assert await aguardar_lock(
                    observer,
                    task,
                    pid=pid_creating,
                    bloqueador=pid_reference,
                    advisory=(NAMESPACE_LOCK_REFERENCIAS, 0),
                ), 'Missão usou tarifas antes do commit'
                await update_diaria_valor(
                    ref.id,
                    DiariaValorUpdate(valor=Decimal('426')),
                    reference,
                    actor,
                )
            finally:
                await reference.rollback()
                async with asyncio.timeout(15):
                    await task
        finally:
            await encerrar(tasks)
    async with AsyncSession(engine) as check:
        nova = await check.scalar(
            select(FragMis).where(FragMis.desc == payload.desc)
        )
        assert nova.custos['totais']['cp|d']['total'] == '852.00'
