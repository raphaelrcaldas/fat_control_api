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
from fcontrol_api.models.cegep.missoes import FragMis
from fcontrol_api.models.shared.users import User
from fcontrol_api.routers.admin.diarias import update_diaria_valor
from fcontrol_api.routers.cegep.comiss import update_cmto
from fcontrol_api.schemas.cegep.comiss import ComissSchema
from fcontrol_api.schemas.cegep.diaria import DiariaValorUpdate
from fcontrol_api.services.comis import (
    bloquear_comissionamentos,
    bloquear_militar_comiss,
    recalcular_cache_comiss,
)
from fcontrol_api.services.missao import (
    NAMESPACE_LOCK_MISSAO,
    NAMESPACE_LOCK_REFERENCIAS,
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
    COMISS,
    USERS,
    cleanup_committed,
    commission,
    mission,
    wait_for_database_lock,
)
from tests.concorrencia import encerrar, pid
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


# ============ Reabertura concorrente (sessões próprias, com commit) ========


async def _cenario_concorrente(engine, n_doc, *, dois_militares, dobrar):
    """Missão `c` (INI..FIM) coberta por um comissionamento fechado do
    militar A; com `dois_militares`, também por um aberto do B (período
    todo do mês, o fechamento dele ajusta `data_fc`).

    `dobrar` deixa a diária duplicada no banco sem recalcular nada: o
    cache da missão (congelada) fica com a tarifa antiga, como depois de
    uma alteração de tarifa feita enquanto o comissionamento estava fechado.
    Devolve o que o teste precisa para agir e conferir; tudo confirmado.
    """
    async with AsyncSession(engine, expire_on_commit=False) as setup:
        users = [UserFactory() for _ in range(2 if dois_militares else 1)]
        setup.add_all(users)
        await setup.flush()
        uids = [u.id for u in users]
        cid_a = await _comiss(setup, uids[0], fechar=True)
        cid_b = await _comiss(setup, uids[1]) if dois_militares else None
        mid = await _missao(setup, n_doc, INI, FIM, [(u, 'c') for u in uids])
        for cid in (cid_a, cid_b):
            if cid is not None:
                await recalcular_cache_comiss(cid, setup)
        diaria = await _diaria_de(setup, mid)
        ref_id, valor_original = diaria.id, diaria.valor
        if dobrar:
            diaria.valor = valor_original * 2
        corpo_a = await _corpo(setup, cid_a, status='aberto')
        corpo_b = (
            await _corpo(
                setup, cid_b, status='fechado', data_fc=FIM.isoformat()
            )
            if dois_militares
            else None
        )
        antes = await _custos(setup, mid)
        await setup.commit()
    return {
        'uids': uids,
        'cid_a': cid_a,
        'cid_b': cid_b,
        'mid': mid,
        'ref_id': ref_id,
        'valor_original': valor_original,
        'corpo_a': corpo_a,
        'corpo_b': corpo_b,
        'antes': antes,
    }


async def _restaurar_diaria(engine, ref_id, valor_original):
    async with AsyncSession(engine) as s:
        ref = await s.get(DiariaValor, ref_id)
        ref.valor = valor_original
        await s.commit()


async def _estado_final(engine, mid, *cids):
    """Missão, histórico e (status, cache) de cada comissionamento, lidos
    por uma sessão nova depois de tudo confirmado."""
    async with AsyncSession(engine) as check:
        custos = await _custos(check, mid)
        historico = await _historico(check, mid)
        comisses = {}
        for cid in cids:
            status = await check.scalar(
                select(Comissionamento.status).where(Comissionamento.id == cid)
            )
            comisses[cid] = (status, await _cache(check, cid))
    return custos, historico, comisses


def _total(custos):
    return Decimal(custos['totais']['cp|c']['total'])


@pytest.mark.parametrize('primeiro', ['tarifa', 'reabertura'])
async def test_reabrir_e_alterar_tarifa_concorrentes_nao_perdem_a_tarifa(
    session, primeiro
):
    """A tarifa pega o lock exclusivo das referências; a reabertura, o
    compartilhado (em `bloquear_missoes`). Uma espera a outra, em qualquer
    ordem, e a missão descongelada termina com a tarifa nova.

    - `tarifa`: a tarifa, parada na comissão, segura o lock; a missão ainda
      está congelada e ela não a toca. A reabertura espera, depois recalcula
      com a tarifa já confirmada (origem `reabertura`).
    - `reabertura`: parada no militar, ela segura o lock compartilhado
      (calcula com a tarifa antiga, que nada muda). A tarifa espera, depois
      acha a missão já descongelada e a recalcula (origem `tarifa`)."""
    engine = session.bind.engine
    cen = await _cenario_concorrente(
        engine, 9921, dois_militares=False, dobrar=False
    )
    uid, cid, mid = cen['uids'][0], cen['cid_a'], cen['mid']
    total_antes = _total(cen['antes'])
    novo_valor = cen['valor_original'] * 2
    try:
        async with (
            AsyncSession(engine, expire_on_commit=False) as b,
            AsyncSession(engine, expire_on_commit=False) as t,
            AsyncSession(engine, expire_on_commit=False) as x,
            AsyncSession(engine) as observer,
        ):
            ub, ator = await b.get(User, uid), await t.get(User, uid)
            payload = ComissSchema.model_validate(cen['corpo_a'])
            pid_b, pid_t, pid_x = await pid(b), await pid(t), await pid(x)
            tasks = []
            try:
                tarifa = update_diaria_valor(
                    cen['ref_id'],
                    DiariaValorUpdate(valor=novo_valor),
                    t,
                    ator,
                )
                reabertura = update_cmto(cid, b, ub, '11gt', payload)
                if primeiro == 'tarifa':
                    await bloquear_comissionamentos([cid], x)
                    tasks.append(t_task := asyncio.create_task(tarifa))
                    await wait_for_database_lock(
                        observer, pid_t, t_task, pid_x, tabela=COMISS
                    )
                    tasks.append(b_task := asyncio.create_task(reabertura))
                    await wait_for_database_lock(
                        observer,
                        pid_b,
                        b_task,
                        pid_t,
                        advisory=(NAMESPACE_LOCK_REFERENCIAS, 0),
                    )
                else:
                    await bloquear_militar_comiss(uid, x)
                    tasks.append(b_task := asyncio.create_task(reabertura))
                    await wait_for_database_lock(
                        observer, pid_b, b_task, pid_x, tabela=USERS
                    )
                    tasks.append(t_task := asyncio.create_task(tarifa))
                    await wait_for_database_lock(
                        observer,
                        pid_t,
                        t_task,
                        pid_b,
                        advisory=(NAMESPACE_LOCK_REFERENCIAS, 0),
                    )
                await x.rollback()
                async with asyncio.timeout(20):
                    resultados = await asyncio.gather(
                        t_task, b_task, return_exceptions=True
                    )
            finally:
                await encerrar(tasks)
        assert not any(isinstance(r, BaseException) for r in resultados), (
            resultados
        )
        custos, historico, comisses = await _estado_final(engine, mid, cid)
        origem = 'reabertura' if primeiro == 'tarifa' else 'tarifa'
        assert _total(custos) == total_antes * 2
        assert custos['_meta']['origem'] == origem
        assert [h.origem for h in historico] == [origem]
        assert _total(custos) > total_antes
        status, cache = comisses[cid]
        assert status == 'aberto'
        assert cache['vals_comp'] == str(total_antes * 2)
        async with AsyncSession(engine) as check:
            ref = await check.get(DiariaValor, cen['ref_id'])
            assert ref.valor == novo_valor
    finally:
        await _restaurar_diaria(engine, cen['ref_id'], cen['valor_original'])
        async with AsyncSession(engine) as cleanup:
            await cleanup_committed(cleanup, cen['uids'])


async def test_reabrir_com_fechamento_de_outro_que_ja_cobre_a_missao(session):
    """O comissionamento do outro militar fecha enquanto a reabertura espera
    o militar dela: o fechamento não precisa de lock de missão, passa e
    termina antes. A reabertura segue (nada a 409: o comissionamento do
    outro já estava no conjunto travado) e a missão continua congelada, por
    ele, com o custo que tinha — sem recálculo, sem histórico."""
    engine = session.bind.engine
    cen = await _cenario_concorrente(
        engine, 9922, dois_militares=True, dobrar=True
    )
    uid_a, uid_b = cen['uids']
    cid_a, cid_b, mid = cen['cid_a'], cen['cid_b'], cen['mid']
    total_antes = _total(cen['antes'])
    try:
        async with (
            AsyncSession(engine, expire_on_commit=False) as b,
            AsyncSession(engine, expire_on_commit=False) as f,
            AsyncSession(engine, expire_on_commit=False) as x,
            AsyncSession(engine) as observer,
        ):
            ub, uf = await b.get(User, uid_a), await f.get(User, uid_b)
            pid_b, pid_x = await pid(b), await pid(x)
            tasks = []
            try:
                await bloquear_militar_comiss(uid_a, x)
                tasks.append(
                    b_task := asyncio.create_task(
                        update_cmto(
                            cid_a,
                            b,
                            ub,
                            '11gt',
                            ComissSchema.model_validate(cen['corpo_a']),
                        )
                    )
                )
                await wait_for_database_lock(
                    observer, pid_b, b_task, pid_x, tabela=USERS
                )
                # A reabertura já travou referências (compartilhado), a
                # missão e o militar A: o fechamento tem de passar por cima.
                async with asyncio.timeout(15):
                    await update_cmto(
                        cid_b,
                        f,
                        uf,
                        '11gt',
                        ComissSchema.model_validate(cen['corpo_b']),
                    )
                await x.rollback()
                async with asyncio.timeout(20):
                    (resultado,) = await asyncio.gather(
                        b_task, return_exceptions=True
                    )
            finally:
                await encerrar(tasks)
        assert not isinstance(resultado, BaseException), repr(resultado)
        custos, historico, comisses = await _estado_final(
            engine, mid, cid_a, cid_b
        )
        assert custos == cen['antes']
        assert historico == []
        assert comisses[cid_a][0] == 'aberto'
        assert comisses[cid_b][0] == 'fechado'
        assert comisses[cid_a][1]['vals_comp'] == str(total_antes)
        assert comisses[cid_b][1]['vals_comp'] == str(total_antes)
    finally:
        await _restaurar_diaria(engine, cen['ref_id'], cen['valor_original'])
        async with AsyncSession(engine) as cleanup:
            await cleanup_committed(cleanup, cen['uids'])


async def test_fechar_outro_espera_a_reabertura_e_congela_o_recalculado(
    session,
):
    """A reabertura já tem o comissionamento do outro militar travado (ele
    cobre a missão) quando este tenta fechar: o fechamento espera, e só
    então congela a missão, já recalculada com a tarifa vigente. Nenhum dos
    dois falha (sem deadlock, sem 409).

    A reabertura é parada na gravação da missão por uma trava de linha de
    outra sessão, depois de ter travado os comissionamentos."""
    engine = session.bind.engine
    cen = await _cenario_concorrente(
        engine, 9923, dois_militares=True, dobrar=True
    )
    uid_a, uid_b = cen['uids']
    cid_a, cid_b, mid = cen['cid_a'], cen['cid_b'], cen['mid']
    total_antes = _total(cen['antes'])
    try:
        async with (
            AsyncSession(engine, expire_on_commit=False) as b,
            AsyncSession(engine, expire_on_commit=False) as f,
            AsyncSession(engine, expire_on_commit=False) as x,
            AsyncSession(engine) as observer,
        ):
            ub, uf = await b.get(User, uid_a), await f.get(User, uid_b)
            pid_b, pid_f, pid_x = await pid(b), await pid(f), await pid(x)
            tasks = []
            try:
                await x.scalar(
                    select(FragMis.id)
                    .where(FragMis.id == mid)
                    .with_for_update(key_share=True)
                )
                tasks.append(
                    b_task := asyncio.create_task(
                        update_cmto(
                            cid_a,
                            b,
                            ub,
                            '11gt',
                            ComissSchema.model_validate(cen['corpo_a']),
                        )
                    )
                )
                await wait_for_database_lock(
                    observer,
                    pid_b,
                    b_task,
                    pid_x,
                    tabela=FragMis.__table__.fullname,
                )
                tasks.append(
                    f_task := asyncio.create_task(
                        update_cmto(
                            cid_b,
                            f,
                            uf,
                            '11gt',
                            ComissSchema.model_validate(cen['corpo_b']),
                        )
                    )
                )
                await wait_for_database_lock(
                    observer, pid_f, f_task, pid_b, tabela=COMISS
                )
                await x.rollback()
                async with asyncio.timeout(20):
                    resultados = await asyncio.gather(
                        b_task, f_task, return_exceptions=True
                    )
            finally:
                await encerrar(tasks)
        assert not any(isinstance(r, BaseException) for r in resultados), (
            resultados
        )
        custos, historico, comisses = await _estado_final(
            engine, mid, cid_a, cid_b
        )
        assert _total(custos) == total_antes * 2
        assert custos['_meta']['origem'] == 'reabertura'
        assert [h.origem for h in historico] == ['reabertura']
        assert comisses[cid_a][0] == 'aberto'
        assert comisses[cid_b][0] == 'fechado'
        assert comisses[cid_a][1]['vals_comp'] == str(total_antes * 2)
        assert comisses[cid_b][1]['vals_comp'] == str(total_antes * 2)
    finally:
        await _restaurar_diaria(engine, cen['ref_id'], cen['valor_original'])
        async with AsyncSession(engine) as cleanup:
            await cleanup_committed(cleanup, cen['uids'])
