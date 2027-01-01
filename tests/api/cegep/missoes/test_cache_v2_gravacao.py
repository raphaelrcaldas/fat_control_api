"""Gravação e exclusão de missão com o cache de custos v2.

Cobre a Tarefa 7: referência ausente (400), missão congelada (409),
comissionamento fechado recusado, histórico de recálculo e os locks CC-1
(conjunto de comissionamentos travado) e CC-3 (militar serializado).
"""

import asyncio
from copy import deepcopy
from datetime import date, datetime, time, timedelta
from http import HTTPStatus

import pytest
from sqlalchemy import delete, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from fcontrol_api.models.cegep.comiss import Comissionamento
from fcontrol_api.models.cegep.custos import CustoHistorico
from fcontrol_api.models.cegep.missoes import (
    FragEtiqueta,
    FragMis,
    PernoiteFrag,
    UserFrag,
)
from fcontrol_api.models.security.logs import UserActionLog
from fcontrol_api.models.shared.users import User
from fcontrol_api.routers.cegep.missao import (
    create_or_update_missao,
    delete_fragmis,
)
from fcontrol_api.schemas.cegep.missoes import (
    FragMisSchema,
    PernoiteFragMis,
    UserFragMis,
)
from fcontrol_api.schemas.cidade import CidadeSchema
from fcontrol_api.schemas.users import UserPublic
from fcontrol_api.services.comis import bloquear_comissionamentos
from fcontrol_api.services.custos.formato import CacheMissaoV2
from fcontrol_api.services.missao import NAMESPACE_LOCK_MILITAR
from tests.concorrencia import aguardar_lock, encerrar, pid
from tests.factories import (
    ComissFactory,
    FragMisFactory,
    UserFactory,
    UserFragFactory,
    UserPromoFactory,
)

pytestmark = pytest.mark.anyio

COMISS = Comissionamento.__table__.fullname


def auth(token):
    return {'Authorization': f'Bearer {token}'}


async def _missao_por_n_doc(session, n_doc):
    return await session.scalar(
        select(FragMis)
        .where(FragMis.n_doc == n_doc)
        .execution_options(populate_existing=True)
    )


# ============ Gravação do cache v2 ============


async def test_grava_v2_com_linhas_e_meta(
    client, session, token, missao_base_payload
):
    payload = deepcopy(missao_base_payload)
    payload['n_doc'] = 9201

    response = await client.post(
        '/cegep/missoes/', headers=auth(token), json=payload
    )
    assert response.status_code == HTTPStatus.OK, response.text

    missao = await _missao_por_n_doc(session, '9201')
    cache = CacheMissaoV2.model_validate(missao.custos)
    assert cache.meta.origem == 'edicao'
    assert cache.meta.versao_formula == 2
    chave = f'{payload["users"][0]["p_g"]}|d'
    assert set(cache.totais) == {chave}
    (pernoite,) = cache.pernoites.values()
    linhas = pernoite.combinacoes[chave].linhas
    assert linhas
    assert all(linha.ref is not None for linha in linhas)


async def test_sem_diaria_vigente_400_com_mensagem(
    client, session, token, missao_base_payload, monkeypatch
):
    commits = []
    original = session.commit

    async def commit_espiao():
        commits.append(1)
        await original()

    monkeypatch.setattr(session, 'commit', commit_espiao)

    payload = deepcopy(missao_base_payload)
    payload['n_doc'] = 9202
    # 2019 é anterior a toda vigência de diária do seed.
    payload['afast'] = datetime(2019, 3, 4, 8).isoformat()
    payload['regres'] = datetime(2019, 3, 7, 18).isoformat()
    payload['pernoites'][0]['data_ini'] = '2019-03-04'
    payload['pernoites'][0]['data_fim'] = '2019-03-07'

    response = await client.post(
        '/cegep/missoes/', headers=auth(token), json=payload
    )
    assert response.status_code == HTTPStatus.BAD_REQUEST, response.text
    mensagem = response.json()['message']
    assert 'Não há valores vigentes para registrar a missão' in mensagem
    assert 'Não há diária vigente' in mensagem
    assert 'SÃO PAULO-SP' in mensagem

    # Nada foi confirmado: o handler não chegou ao commit e, ao reverter a
    # transação do pedido (o que o `get_session` faz ao fechar), a missão
    # não existe.
    assert commits == []
    await session.rollback()
    assert await _missao_por_n_doc(session, '9202') is None


async def test_posto_sem_grupo_400(
    client, session, token, users, missao_base_payload, monkeypatch
):
    # O seed não tem grupo de diária para aspirante.
    session.add(
        UserPromoFactory(
            user_id=users[0].id, p_g='as', data_promo=date(2001, 1, 1)
        )
    )
    await session.commit()

    commits = []
    original = session.commit

    async def commit_espiao():
        commits.append(1)
        await original()

    monkeypatch.setattr(session, 'commit', commit_espiao)

    payload = deepcopy(missao_base_payload)
    payload['n_doc'] = 9203

    response = await client.post(
        '/cegep/missoes/', headers=auth(token), json=payload
    )
    assert response.status_code == HTTPStatus.BAD_REQUEST, response.text
    assert 'não tem grupo de diária' in response.json()['message']
    # Nada foi confirmado: o handler não chegou ao commit.
    assert commits == []


# ============ Missão congelada e comissionamento fechado ============


async def _fechar(session, comiss):
    comiss.status = 'fechado'
    await session.commit()


async def _criar_missao_comiss(client, session, token, payload):
    response = await client.post(
        '/cegep/missoes/', headers=auth(token), json=payload
    )
    assert response.status_code == HTTPStatus.OK, response.text
    return await _missao_por_n_doc(session, str(payload['n_doc']))


async def test_missao_congelada_edicao_409(
    client, session, token, user_with_comiss, missao_payload_comiss
):
    _, comiss = user_with_comiss
    missao = await _criar_missao_comiss(
        client, session, token, missao_payload_comiss
    )
    await _fechar(session, comiss)
    custos_antes = deepcopy(missao.custos)

    payload = deepcopy(missao_payload_comiss)
    payload['id'] = missao.id
    payload['desc'] = 'Tentativa de edição'
    response = await client.post(
        '/cegep/missoes/', headers=auth(token), json=payload
    )

    assert response.status_code == HTTPStatus.CONFLICT, response.text
    assert response.json()['message'] == (
        f'Missão vinculada a comissionamento fechado ({comiss.id}); '
        'reabra o comissionamento para editar a missão.'
    )
    missao = await _missao_por_n_doc(session, '4001')
    assert missao.desc != 'Tentativa de edição'
    assert missao.custos == custos_antes


async def test_missao_congelada_status_409(
    client, session, token, user_with_comiss, missao_payload_comiss
):
    _, comiss = user_with_comiss
    missao = await _criar_missao_comiss(
        client, session, token, missao_payload_comiss
    )
    await _fechar(session, comiss)

    payload = deepcopy(missao_payload_comiss)
    payload['id'] = missao.id
    payload['status'] = 'pendente'
    response = await client.post(
        '/cegep/missoes/', headers=auth(token), json=payload
    )

    assert response.status_code == HTTPStatus.CONFLICT, response.text
    missao = await _missao_por_n_doc(session, '4001')
    assert missao.status == 'regular'


async def test_mudar_status_nao_altera_custos(
    client, session, token, user_with_comiss, missao_payload_comiss
):
    missao = await _criar_missao_comiss(
        client, session, token, missao_payload_comiss
    )
    totais_antes = deepcopy(missao.custos['totais'])

    payload = deepcopy(missao_payload_comiss)
    payload['id'] = missao.id
    payload['status'] = 'pendente'
    response = await client.post(
        '/cegep/missoes/', headers=auth(token), json=payload
    )
    assert response.status_code == HTTPStatus.OK, response.text

    missao = await _missao_por_n_doc(session, '4001')
    assert missao.status == 'pendente'
    assert missao.custos['totais'] == totais_antes

    # A sessão é compartilhada com o app e a recarga acima deixa
    # `users` (noload) vazio: o detalhe precisa ler do banco.
    session.expunge_all()
    response = await client.get(
        f'/cegep/missoes/{missao.id}', headers=auth(token)
    )
    assert response.status_code == HTTPStatus.OK, response.text
    assert response.json()['data']['situacao_custo'] == 'ok'


async def test_missao_congelada_exclusao_409(
    client, session, token, user_with_comiss, missao_payload_comiss
):
    _, comiss = user_with_comiss
    missao = await _criar_missao_comiss(
        client, session, token, missao_payload_comiss
    )
    await _fechar(session, comiss)

    response = await client.delete(
        f'/cegep/missoes/{missao.id}', headers=auth(token)
    )

    assert response.status_code == HTTPStatus.CONFLICT, response.text
    assert f'({comiss.id})' in response.json()['message']
    assert await _missao_por_n_doc(session, '4001') is not None


async def test_missao_nova_em_comiss_fechado_recusada(
    client, session, token, user_with_comiss, missao_payload_comiss
):
    """A recusa vem de `verificar_usrs_comiss`, que responde 400."""
    _, comiss = user_with_comiss
    await _fechar(session, comiss)
    cache_antes = deepcopy(comiss.cache_calc)

    response = await client.post(
        '/cegep/missoes/', headers=auth(token), json=missao_payload_comiss
    )

    assert response.status_code == HTTPStatus.BAD_REQUEST, response.text
    assert (
        'têm comissionamento fechado cobrindo' in (response.json()['message'])
    )
    await session.refresh(comiss)
    assert comiss.status == 'fechado'
    assert comiss.cache_calc == cache_antes


async def test_missao_de_outra_org_congelada_responde_404(
    client, session, token, users, missao_base_payload
):
    """Isolamento entre orgs: o id de outra org é 404, mesmo congelado lá.

    A rechecagem de congelamento só vale para missão da org ativa; senão a
    resposta 409 vazaria ids de comissionamentos da outra org.
    """
    user, _ = users
    hoje = date.today()
    ini, fim = hoje + timedelta(days=5), hoje + timedelta(days=8)
    outra = FragMisFactory(
        tipo_doc='om',
        tipo='adm',
        acrec_desloc=False,
        indenizavel=True,
        afast=datetime.combine(ini, time(8)),
        regres=datetime.combine(fim, time(18)),
        uae='1gt',
    )
    session.add(outra)
    await session.flush()
    session.add(
        UserFragFactory(
            frag_id=outra.id, user_id=user.id, sit='c', p_g=user.p_g
        )
    )
    comiss = ComissFactory(
        user_id=user.id,
        status='fechado',
        uae='1gt',
        data_ab=hoje,
        data_fc=hoje + timedelta(days=30),
    )
    session.add(comiss)
    await session.commit()

    payload = deepcopy(missao_base_payload)
    payload['id'] = outra.id
    payload['n_doc'] = 9206
    response = await client.post(
        '/cegep/missoes/', headers=auth(token), json=payload
    )

    assert response.status_code == HTTPStatus.NOT_FOUND, response.text
    mensagem = response.json()['message']
    assert mensagem == 'Missão não encontrada'
    assert 'fechado' not in mensagem
    assert str(comiss.id) not in mensagem


# ============ Histórico ============


async def test_historico_registrado_na_edicao(
    client, session, token, users, missao_base_payload
):
    user, _ = users
    payload = deepcopy(missao_base_payload)
    payload['n_doc'] = 9204
    response = await client.post(
        '/cegep/missoes/', headers=auth(token), json=payload
    )
    assert response.status_code == HTTPStatus.OK, response.text
    missao = await _missao_por_n_doc(session, '9204')

    async def linhas_historico():
        return list(
            await session.scalars(
                select(CustoHistorico)
                .where(CustoHistorico.missao_id == missao.id)
                .order_by(CustoHistorico.id)
            )
        )

    # Criação: não há cache anterior, mas há totais novos.
    criacao = await linhas_historico()
    assert len(criacao) == 1
    assert criacao[0].origem == 'edicao'
    assert criacao[0].versao_antes is None
    assert criacao[0].user_id == user.id

    # Salvar sem mudar nada não grava histórico (os ids dos pernoites
    # mudam, os totais não).
    payload['id'] = missao.id
    response = await client.post(
        '/cegep/missoes/', headers=auth(token), json=payload
    )
    assert response.status_code == HTTPStatus.OK, response.text
    assert len(await linhas_historico()) == 1

    # Editar um pernoite muda os totais: uma linha nova.
    payload['pernoites'][0]['meia_diaria'] = True
    response = await client.post(
        '/cegep/missoes/', headers=auth(token), json=payload
    )
    assert response.status_code == HTTPStatus.OK, response.text
    historico = await linhas_historico()
    assert len(historico) == 2
    assert historico[1].versao_antes == 2
    assert historico[1].totais_antes != historico[1].totais_depois
    assert historico[1].user_id == user.id


async def test_historico_registrado_quando_so_os_dias_mudam(
    client, session, token, users, missao_base_payload
):
    """Mesmo total e mesmas diárias, dias diferentes: grava histórico."""
    user, _ = users
    inicio = date.fromisoformat(
        missao_base_payload['pernoites'][0]['data_ini']
    )
    payload = deepcopy(missao_base_payload)
    payload['n_doc'] = 9207
    # Internacional: o layout de pernoites deste teste não segue o
    # encadeamento exigido de missão nacional, que não é o assunto aqui.
    payload['internacional'] = True
    payload['afast'] = datetime.combine(inicio, time(8, 0)).isoformat()
    payload['regres'] = datetime.combine(
        inicio + timedelta(days=1), time(18, 0)
    ).isoformat()
    base = payload['pernoites'][0]
    base['data_ini'] = inicio.isoformat()
    base['data_fim'] = (inicio + timedelta(days=1)).isoformat()
    response = await client.post(
        '/cegep/missoes/', headers=auth(token), json=payload
    )
    assert response.status_code == HTTPStatus.OK, response.text
    missao = await _missao_por_n_doc(session, '9207')
    antes = deepcopy(missao.custos['totais'])

    # Uma diária (1 dia) vira duas meias diárias (2 dias): o mesmo total.
    payload['id'] = missao.id
    payload['pernoites'] = [
        {**base, 'data_ini': dia.isoformat(), 'data_fim': dia.isoformat()}
        | {'meia_diaria': True}
        for dia in (inicio, inicio + timedelta(days=1))
    ]
    response = await client.post(
        '/cegep/missoes/', headers=auth(token), json=payload
    )
    assert response.status_code == HTTPStatus.OK, response.text
    await session.refresh(missao)
    depois = missao.custos['totais']
    chave = next(iter(antes))
    assert depois[chave]['total'] == antes[chave]['total']
    assert depois[chave]['diarias'] == antes[chave]['diarias']
    assert (antes[chave]['dias'], depois[chave]['dias']) == (1, 2)

    historico = list(
        await session.scalars(
            select(CustoHistorico)
            .where(CustoHistorico.missao_id == missao.id)
            .order_by(CustoHistorico.id)
            .execution_options(populate_existing=True)
        )
    )
    assert len(historico) == 2
    assert historico[1].totais_antes[chave]['dias'] == 1
    assert historico[1].totais_depois[chave]['dias'] == 2
    assert (
        historico[1].totais_antes[chave]['total']
        == (historico[1].totais_depois[chave]['total'])
    )
    assert historico[1].user_id == user.id


async def test_historico_registrado_na_exclusao(
    client, session, token, users, missao_base_payload
):
    user, _ = users
    payload = deepcopy(missao_base_payload)
    payload['n_doc'] = 9205
    response = await client.post(
        '/cegep/missoes/', headers=auth(token), json=payload
    )
    assert response.status_code == HTTPStatus.OK, response.text
    missao = await _missao_por_n_doc(session, '9205')
    mid = missao.id

    response = await client.delete(
        f'/cegep/missoes/{mid}', headers=auth(token)
    )
    assert response.status_code == HTTPStatus.OK, response.text

    historico = list(
        await session.scalars(
            select(CustoHistorico)
            .where(CustoHistorico.missao_id == mid)
            .order_by(CustoHistorico.id)
            .execution_options(populate_existing=True)
        )
    )
    # Criação + exclusão; a exclusão guarda o cache anterior e nenhum depois.
    assert len(historico) == 2
    exclusao = historico[-1]
    assert exclusao.origem == 'edicao'
    assert exclusao.totais_depois == {}
    assert exclusao.versao_depois == 0
    assert exclusao.versao_antes == 2
    assert exclusao.totais_antes
    assert exclusao.user_id == user.id


# ============ Concorrência (sessões independentes, com commit) ============


async def _limpar(engine, user_ids):
    """Remove só os dados confirmados pelas sessões de concorrência."""
    async with AsyncSession(engine) as s:
        mids = list(
            await s.scalars(
                select(UserFrag.frag_id).where(UserFrag.user_id.in_(user_ids))
            )
        )
        await s.execute(
            delete(CustoHistorico).where(
                or_(
                    CustoHistorico.user_id.in_(user_ids),
                    CustoHistorico.missao_id.in_(mids),
                )
            )
        )
        await s.execute(
            delete(UserActionLog).where(UserActionLog.user_id.in_(user_ids))
        )
        for cls in (PernoiteFrag, UserFrag, FragEtiqueta):
            await s.execute(delete(cls).where(cls.frag_id.in_(mids)))
        await s.execute(delete(FragMis).where(FragMis.id.in_(mids)))
        await s.execute(
            delete(Comissionamento).where(
                Comissionamento.user_id.in_(user_ids)
            )
        )
        await s.execute(delete(User).where(User.id.in_(user_ids)))
        await s.commit()


async def _participante(session, user, sit):
    await session.refresh(user, ['posto', 'promocoes', 'antiguidade'])
    return UserFragMis(
        user_id=user.id,
        p_g=user.p_g,
        sit=sit,
        user=UserPublic.model_validate(user),
    )


def _payload(n_doc, participantes, ini, fim):
    return FragMisSchema(
        n_doc=n_doc,
        tipo_doc='om',
        indenizavel=True,
        acrec_desloc=False,
        afast=datetime.combine(ini, time(8)),
        regres=datetime.combine(fim, time(18)),
        desc=f'Missão concorrente {n_doc}',
        obs='',
        tipo='adm',
        pernoites=[
            PernoiteFragMis(
                acrec_desloc=False,
                data_ini=ini,
                data_fim=fim,
                meia_diaria=False,
                obs='',
                cidade_id=3550308,
                cidade=CidadeSchema(codigo=3550308, nome='Sao Paulo', uf='SP'),
            )
        ],
        users=participantes,
    )


async def _gravar(payload, session, user_id):
    """O que o `get_session` faz: reverte a transação se o handler falha."""
    ator = await session.get(User, user_id)
    try:
        return await create_or_update_missao(payload, session, ator, '11gt')
    except BaseException:
        await session.rollback()
        raise


async def test_cc1_conjunto_travado(session):
    """Conjunto de comissionamentos relocalizado fora do travado: 409.

    A comissão X (menor id) do participante A é alargada por outra
    transação depois de a gravação travar só a Y. Pedir o lock de X com Y
    em mãos inverteria a ordem global e fecharia ciclo com quem trava X e
    depois Y. A gravação deve responder 409 sem pedir X.
    """
    engine = session.bind.engine
    ini, fim = date(2026, 10, 10), date(2026, 10, 12)
    async with AsyncSession(engine, expire_on_commit=False) as setup:
        a, b = UserFactory(), UserFactory()
        setup.add_all([a, b])
        await setup.flush()
        setup.add_all(
            UserPromoFactory(user_id=u.id, p_g=u.p_g) for u in (a, b)
        )
        x = ComissFactory(
            user_id=a.id, data_ab=date(2026, 10, 1), data_fc=date(2026, 10, 5)
        )
        setup.add(x)
        await setup.flush()
        y = ComissFactory(
            user_id=b.id, data_ab=date(2026, 10, 1), data_fc=date(2026, 10, 31)
        )
        setup.add(y)
        await setup.flush()
        payload = _payload(
            9301,
            [
                await _participante(setup, a, 'c'),
                await _participante(setup, b, 'c'),
            ],
            ini,
            fim,
        )
        ids = (x.id, y.id)
        uids = [a.id, b.id]
        await setup.commit()
    assert ids[0] < ids[1]
    tasks = []
    try:
        async with (
            AsyncSession(engine, expire_on_commit=False) as holder,
            AsyncSession(engine, expire_on_commit=False) as widener,
            AsyncSession(engine, expire_on_commit=False) as outro,
            AsyncSession(engine, expire_on_commit=False) as gravador,
            AsyncSession(engine) as observer,
        ):
            try:
                pid_gravador = await pid(gravador)
                pid_holder = await pid(holder)
                pid_outro = await pid(outro)

                # H segura Y: a gravação calcula o conjunto {Y} e espera.
                await bloquear_comissionamentos([ids[1]], holder)
                tasks.append(
                    escrita := asyncio.create_task(
                        _gravar(payload, gravador, uids[0])
                    )
                )
                assert await aguardar_lock(
                    observer,
                    escrita,
                    pid=pid_gravador,
                    bloqueador=pid_holder,
                    tabela=COMISS,
                ), 'A gravação não esperou a comissão Y'

                # Durante a espera, X passa a cobrir a missão do
                # participante A e um terceiro segura X.
                x_db = await widener.get(Comissionamento, ids[0])
                x_db.data_fc = date(2026, 10, 31)
                await widener.commit()
                await bloquear_comissionamentos([ids[0]], outro)

                await holder.commit()
                # Com o protocolo antigo, a gravação pediria X e esperaria
                # o terceiro; com o conjunto travado ela termina sozinha
                # em 409.
                assert not await aguardar_lock(
                    observer,
                    escrita,
                    pid=pid_gravador,
                    bloqueador=pid_outro,
                    tabela=COMISS,
                ), 'A gravação pediu X segurando Y'

                # O terceiro segue a ordem (X, depois Y): se a gravação
                # ainda segurasse Y e esperasse X, este pedido fecharia o
                # ciclo.
                tasks.append(
                    fecha_ciclo := asyncio.create_task(
                        bloquear_comissionamentos([ids[1]], outro)
                    )
                )
                async with asyncio.timeout(15):
                    resultado = await asyncio.gather(
                        escrita, fecha_ciclo, return_exceptions=True
                    )
                await outro.commit()
            finally:
                await encerrar(tasks)

        erro_escrita, erro_ciclo = resultado
        assert erro_ciclo is None, f'ciclo de locks: {erro_ciclo!r}'
        assert getattr(erro_escrita, 'status_code', None) == (
            HTTPStatus.CONFLICT
        ), repr(erro_escrita)
        assert 'mudaram durante a gravação' in erro_escrita.detail
        async with AsyncSession(engine) as check:
            assert not (
                await check.scalars(
                    select(FragMis.id).where(FragMis.n_doc == '9301')
                )
            ).all()
    finally:
        await _limpar(engine, uids)


async def test_cc3_missoes_sobrepostas_serializadas(session):
    """Duas gravações do mesmo militar em datas que se sobrepõem.

    A primeira segura o commit depois de passar pela checagem de conflito;
    a segunda precisa esperar o lock do militar e, ao prosseguir, enxergar
    a missão confirmada (400). Sem o lock ambas passariam pela checagem e
    confirmariam diária dupla para as mesmas datas.
    """
    engine = session.bind.engine
    async with AsyncSession(engine, expire_on_commit=False) as setup:
        user = UserFactory()
        setup.add(user)
        await setup.flush()
        setup.add(UserPromoFactory(user_id=user.id, p_g=user.p_g))
        participante = await _participante(setup, user, 'd')
        primeira = _payload(
            9401, [participante], date(2026, 10, 10), date(2026, 10, 12)
        )
        segunda = _payload(
            9402, [participante], date(2026, 10, 11), date(2026, 10, 13)
        )
        uid = user.id
        await setup.commit()
    tasks = []
    try:
        async with (
            AsyncSession(engine, expire_on_commit=False) as s1,
            AsyncSession(engine, expire_on_commit=False) as s2,
            AsyncSession(engine) as observer,
        ):
            try:
                pid1, pid2 = await pid(s1), await pid(s2)
                chegou_ao_commit = asyncio.Event()
                liberar_commit = asyncio.Event()
                commit_original = s1.commit

                async def commit_retido():
                    chegou_ao_commit.set()
                    await liberar_commit.wait()
                    await commit_original()

                s1.commit = commit_retido
                tasks.append(
                    t1 := asyncio.create_task(_gravar(primeira, s1, uid))
                )
                async with asyncio.timeout(10):
                    await chegou_ao_commit.wait()

                tasks.append(
                    t2 := asyncio.create_task(_gravar(segunda, s2, uid))
                )
                bloqueada = await aguardar_lock(
                    observer,
                    t2,
                    pid=pid2,
                    bloqueador=pid1,
                    advisory=(NAMESPACE_LOCK_MILITAR, uid),
                )
                liberar_commit.set()
                resultado = await asyncio.wait_for(
                    asyncio.gather(t1, t2, return_exceptions=True), 15
                )
            finally:
                await encerrar(tasks)
        assert bloqueada, 'A segunda gravação não esperou o militar'

        r1, r2 = resultado
        assert not isinstance(r1, BaseException), repr(r1)
        assert getattr(r2, 'status_code', None) == HTTPStatus.BAD_REQUEST, (
            repr(r2)
        )
        assert 'conflito' in r2.detail.lower()
        async with AsyncSession(engine) as check:
            n_docs = set(
                await check.scalars(
                    select(FragMis.n_doc)
                    .join(UserFrag, UserFrag.frag_id == FragMis.id)
                    .where(UserFrag.user_id == uid)
                )
            )
        assert n_docs == {'9401'}
    finally:
        await _limpar(engine, [uid])


async def _excluir(mid, session, user_id):
    """O que o `get_session` faz: reverte a transação se o handler falha."""
    ator = await session.get(User, user_id)
    try:
        return await delete_fragmis(mid, session, ator, '11gt')
    except BaseException:
        await session.rollback()
        raise


@pytest.mark.parametrize('acao', ['edicao', 'exclusao'])
async def test_fechamento_concorrente_congela_missao(session, acao):
    """Fechamento que commita enquanto a gravação espera a comissão.

    A checagem de congelamento anterior ao lock da comissão não vê o
    fechamento ainda não confirmado. Depois de obter o lock a gravação
    precisa reler o congelamento: sem isso a edição tira a missão do
    comissionamento já fechado e a exclusão reescreve o `cache_calc` dele.
    """
    engine = session.bind.engine
    ini, fim = date(2026, 10, 10), date(2026, 10, 12)
    async with AsyncSession(engine, expire_on_commit=False) as setup:
        user = UserFactory()
        setup.add(user)
        await setup.flush()
        setup.add(UserPromoFactory(user_id=user.id, p_g=user.p_g))
        comiss = ComissFactory(
            user_id=user.id,
            data_ab=date(2026, 10, 1),
            data_fc=date(2026, 10, 31),
        )
        setup.add(comiss)
        await setup.flush()
        participante_c = await _participante(setup, user, 'c')
        participante_d = await _participante(setup, user, 'd')
        uid, cid = user.id, comiss.id
        await setup.commit()
    criar = _payload(9501, [participante_c], ini, fim)
    try:
        async with AsyncSession(engine, expire_on_commit=False) as criador:
            await _gravar(criar, criador, uid)
        async with AsyncSession(engine) as leitor:
            mid = await leitor.scalar(
                select(FragMis.id).where(FragMis.n_doc == '9501')
            )
            cache_antes = await leitor.scalar(
                select(Comissionamento.cache_calc).where(
                    Comissionamento.id == cid
                )
            )
        assert mid is not None
        assert cache_antes['missoes_count'] == 1

        # A edição remove o militar `c` da comissão: sai do footprint novo.
        edicao = _payload(9501, [participante_d], ini, fim)
        edicao.id = mid
        edicao.desc = 'Edição durante o fechamento'

        tasks = []
        async with (
            AsyncSession(engine, expire_on_commit=False) as fechador,
            AsyncSession(engine, expire_on_commit=False) as gravador,
            AsyncSession(engine) as observer,
        ):
            try:
                pid_fechador = await pid(fechador)
                pid_gravador = await pid(gravador)

                # F trava a comissão e a fecha, sem confirmar ainda.
                await bloquear_comissionamentos([cid], fechador)
                alvo = await fechador.get(Comissionamento, cid)
                alvo.status = 'fechado'
                await fechador.flush()

                if acao == 'edicao':
                    escrita = _gravar(edicao, gravador, uid)
                else:
                    escrita = _excluir(mid, gravador, uid)
                tasks.append(tarefa := asyncio.create_task(escrita))
                assert await aguardar_lock(
                    observer,
                    tarefa,
                    pid=pid_gravador,
                    bloqueador=pid_fechador,
                    tabela=COMISS,
                ), 'A gravação não esperou a comissão'

                await fechador.commit()
                async with asyncio.timeout(15):
                    resultado = await asyncio.gather(
                        tarefa, return_exceptions=True
                    )
            finally:
                await encerrar(tasks)

        (erro,) = resultado
        assert getattr(erro, 'status_code', None) == HTTPStatus.CONFLICT, repr(
            erro
        )
        assert 'Missão vinculada a comissionamento fechado' in erro.detail
        async with AsyncSession(engine) as check:
            missao = await check.scalar(
                select(FragMis)
                .where(FragMis.id == mid)
                .execution_options(populate_existing=True)
            )
            assert missao is not None
            assert missao.desc != 'Edição durante o fechamento'
            sits = list(
                await check.scalars(
                    select(UserFrag.sit).where(UserFrag.frag_id == mid)
                )
            )
            assert sits == ['c']
            comiss_db = await check.get(Comissionamento, cid)
            await check.refresh(comiss_db)
            assert comiss_db.status == 'fechado'
            assert comiss_db.cache_calc == cache_antes
    finally:
        await _limpar(engine, [uid])
