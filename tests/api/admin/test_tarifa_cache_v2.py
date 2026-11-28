"""Alteração das tabelas de diária e de soldo com o cache de custos v2.

Cobre a Tarefa 9: a alteração é recusada (400, sem gravar nada) só quando
deixa missão viva com falta NOVA de valor vigente (E3); missão viva com
histórico é recalculada com origem `tarifa`; missão congelada (de
comissionamento fechado) nunca é tocada; e os comissionamentos abertos
afetados são reagregados sempre, inclusive por alteração de soldo (FI-2).
"""

import asyncio
from copy import deepcopy
from datetime import date, datetime, time
from decimal import Decimal
from http import HTTPStatus

import pytest
from sqlalchemy import delete, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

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
    delete_diaria_valor,
    update_diaria_valor,
)
from fcontrol_api.routers.admin.soldos import (
    create_soldo,
    delete_soldo,
    update_soldo,
)
from fcontrol_api.schemas.cegep.diaria import (
    DiariaValorCreate,
    DiariaValorUpdate,
)
from fcontrol_api.schemas.cegep.soldo import SoldoCreate, SoldoUpdate
from fcontrol_api.services.comis import (
    bloquear_comissionamentos,
    recalcular_cache_comiss,
)
from fcontrol_api.services.custos import (
    carregar_caches_custo,
    fotografar_caches_custo,
)
from fcontrol_api.services.missao import (
    NAMESPACE_LOCK_REFERENCIAS,
    aplicar_custos_missao,
    bloquear_referencias_custo,
    mensagem_sem_referencia,
    recalcular_custos_missoes,
)
from tests.concorrencia import aguardar_lock, encerrar, pid
from tests.factories import (
    ComissFactory,
    DiariaValorFactory,
    FragMisFactory,
    PernoiteFragFactory,
    UserFactory,
    UserFragFactory,
)

pytestmark = pytest.mark.anyio

INI, FIM = date(2026, 10, 10), date(2026, 10, 12)
ABERTURA, FECHAMENTO = date(2026, 10, 1), date(2026, 10, 31)


def auth(token):
    return {'Authorization': f'Bearer {token}'}


async def _missao(
    session, n_doc, ini, fim, militares, *, calcular=True, p_g='cp'
):
    """Missão de um pernoite em São Paulo; `militares` = [(user_id, sit)].

    Com `calcular=False` nasce sem cache (`custos={}`), como a missão que já
    estava sem valor vigente antes da alteração.
    """
    missao = FragMisFactory(
        n_doc=str(n_doc),
        tipo_doc='om',
        tipo='adm',
        acrec_desloc=False,
        indenizavel=True,
        afast=datetime.combine(ini, time(8)),
        regres=datetime.combine(fim, time(18)),
    )
    session.add(missao)
    await session.flush()
    pernoite = PernoiteFragFactory(
        frag_id=missao.id,
        cidade_id=3550308,
        data_ini=ini,
        data_fim=fim,
        acrec_desloc=False,
        meia_diaria=False,
        obs='',
    )
    users_frag = [
        UserFragFactory(frag_id=missao.id, user_id=uid, sit=sit, p_g=p_g)
        for uid, sit in militares
    ]
    session.add_all([pernoite, *users_frag])
    await session.flush()
    if calcular:
        aplicar_custos_missao(
            missao,
            users_frag,
            [pernoite],
            await carregar_caches_custo(session),
        )
        await session.flush()
    return missao.id


async def _comiss(session, user_id, *, fechar=False):
    comiss = ComissFactory(
        user_id=user_id,
        data_ab=ABERTURA,
        data_fc=FECHAMENTO,
        dias_cumprir=2,
    )
    session.add(comiss)
    await session.flush()
    await recalcular_cache_comiss(comiss.id, session)
    if fechar:
        comiss.status = 'fechado'
        await session.flush()
    return comiss.id


async def _custos(session, missao_id):
    return deepcopy(
        await session.scalar(
            select(FragMis.custos).where(FragMis.id == missao_id)
        )
    )


async def _cache(session, comiss_id):
    return deepcopy(
        await session.scalar(
            select(Comissionamento.cache_calc).where(
                Comissionamento.id == comiss_id
            )
        )
    )


async def _historico(session, missao_id):
    return list(
        await session.scalars(
            select(CustoHistorico)
            .where(CustoHistorico.missao_id == missao_id)
            .order_by(CustoHistorico.id)
            .execution_options(populate_existing=True)
        )
    )


async def _diaria_de(session, missao_id):
    """Linha de diária que o cache da missão usou (cp, sit `c`/`d`)."""
    custos = await _custos(session, missao_id)
    pernoite = next(iter(custos['pernoites'].values()))
    combinacao = next(
        c for chave, c in pernoite['combinacoes'].items() if chave != 'cp|g'
    )
    ref_id = combinacao['linhas'][0]['ref']['id']
    return await session.get(DiariaValor, ref_id)


async def _requisitar_recusada(
    client, session, monkeypatch, metodo, url, token, json
):
    """Faz a requisição e devolve a resposta, revertendo o que o handler
    gravou: o que o `get_session` faz quando o handler falha. A sessão do
    teste não pode dar rollback total, então o handler roda dentro de um
    savepoint; o espião garante que ele não confirmou nada."""
    commits = []
    original = session.commit

    async def commit_espiao():
        commits.append(1)
        await original()

    monkeypatch.setattr(session, 'commit', commit_espiao)
    savepoint = await session.begin_nested()
    response = await client.request(
        metodo, url, headers=auth(token), json=json
    )
    await savepoint.rollback()
    assert commits == [], 'A alteração recusada confirmou a transação'
    return response


# ============ Recálculo das vivas, histórico e reagregação ============


async def test_editar_diaria_recalcula_vivas_com_historico(
    client, session, token_sistema, users
):
    user, _ = users
    uid = user.id
    comiss_id = await _comiss(session, uid)
    mid = await _missao(session, 9601, INI, FIM, [(uid, 'c')])
    await recalcular_cache_comiss(comiss_id, session)
    antes = await _custos(session, mid)
    cache_antes = await _cache(session, comiss_id)
    total_antes = Decimal(antes['totais']['cp|c']['total'])
    assert total_antes > 0
    assert cache_antes['vals_comp'] == str(total_antes)
    diaria = await _diaria_de(session, mid)
    novo_valor = diaria.valor * 2

    response = await client.put(
        f'/admin/diarias/valores/{diaria.id}',
        headers=auth(token_sistema),
        json={'valor': float(novo_valor)},
    )

    assert response.status_code == HTTPStatus.OK, response.text
    depois = await _custos(session, mid)
    assert Decimal(depois['totais']['cp|c']['total']) == total_antes * 2
    assert depois['_meta']['origem'] == 'tarifa'
    (linha,) = await _historico(session, mid)
    assert linha.origem == 'tarifa'
    assert linha.user_id == uid
    assert linha.versao_antes == 2
    assert linha.totais_antes != linha.totais_depois
    cache_depois = await _cache(session, comiss_id)
    assert cache_depois['vals_comp'] == str(total_antes * 2)
    assert cache_depois['dias_comp'] == cache_antes['dias_comp']


async def test_soldo_reagrega_comissao(client, session, token_sistema, users):
    """FI-2: alteração de soldo reagrega o comissionamento aberto.

    O `cache_calc` é desatualizado de propósito antes da alteração; depois
    dela, `dias_comp` e `vals_comp` voltam a acompanhar a missão `c`, e a
    gratificação `g` da mesma missão muda com o soldo.
    """
    user, other = users
    uid, oid = user.id, other.id
    comiss_id = await _comiss(session, uid)
    mid = await _missao(session, 9602, INI, FIM, [(uid, 'c'), (oid, 'g')])
    await recalcular_cache_comiss(comiss_id, session)
    custos = await _custos(session, mid)
    esperado_c = custos['totais']['cp|c']
    grat_antes = Decimal(custos['totais']['cp|g']['total'])
    cache = await _cache(session, comiss_id)
    assert cache['vals_comp'] == esperado_c['total']
    cache['vals_comp'] = '0.00'
    cache['dias_comp'] = 0
    await session.execute(
        update(Comissionamento)
        .where(Comissionamento.id == comiss_id)
        .values(cache_calc=cache)
    )
    soldo = await session.scalar(
        select(Soldo).where(Soldo.pg == 'cp', Soldo.data_fim.is_(None))
    )

    response = await client.put(
        f'/admin/soldos/{soldo.id}',
        headers=auth(token_sistema),
        json={'valor': float(soldo.valor * 2)},
    )

    assert response.status_code == HTTPStatus.OK, response.text
    depois = await _custos(session, mid)
    assert Decimal(depois['totais']['cp|g']['total']) == grat_antes * 2
    assert depois['totais']['cp|c'] == esperado_c
    cache_depois = await _cache(session, comiss_id)
    assert cache_depois['vals_comp'] == esperado_c['total']
    assert cache_depois['dias_comp'] == esperado_c['dias']
    assert cache_depois['dias_comp'] > 0


# ============ Congeladas ============


async def _cenario_congelado(session, users, n_doc_congelada, n_doc_viva):
    """Missão congelada (militar A, comissionamento fechado) e missão viva
    (militar B, sem comissionamento) no mesmo período."""
    a, b = users
    aid, bid = a.id, b.id
    comiss_id = await _comiss(session, aid, fechar=True)
    congelada = await _missao(session, n_doc_congelada, INI, FIM, [(aid, 'c')])
    await recalcular_cache_comiss(comiss_id, session)
    viva = await _missao(session, n_doc_viva, INI, FIM, [(bid, 'd')])
    return comiss_id, congelada, viva


async def test_tarifa_ignora_congeladas_na_checagem(
    client, session, token_sistema, users, monkeypatch
):
    comiss_id, congelada, viva = await _cenario_congelado(
        session, users, 9603, 9604
    )
    diaria = await _diaria_de(session, congelada)
    diaria_id, grupo_pg, grupo_cid, valor = (
        diaria.id,
        diaria.grupo_pg,
        diaria.grupo_cid,
        diaria.valor,
    )
    custos_congelada = await _custos(session, congelada)
    custos_viva = await _custos(session, viva)
    cache_fechado = await _cache(session, comiss_id)

    # Encurtar a vigência deixa as duas descobertas; o 400 lista só a viva.
    response = await _requisitar_recusada(
        client,
        session,
        monkeypatch,
        'PUT',
        f'/admin/diarias/valores/{diaria_id}',
        token_sistema,
        {'data_fim': '2026-10-01'},
    )
    assert response.status_code == HTTPStatus.BAD_REQUEST, response.text
    mensagem = response.json()['message']
    assert '11GT OM 9604 (10/10/2026)' in mensagem
    assert '9603' not in mensagem
    assert await _custos(session, viva) == custos_viva
    assert await _custos(session, congelada) == custos_congelada

    # Cria-se a vigência que cobre a viva; a anterior é encerrada por isso.
    response = await client.post(
        '/admin/diarias/valores/',
        headers=auth(token_sistema),
        json={
            'grupo_pg': grupo_pg,
            'grupo_cid': grupo_cid,
            'valor': float(valor * 3),
            'data_inicio': '2026-10-02',
        },
    )
    assert response.status_code == HTTPStatus.CREATED, response.text

    # A viva foi recalculada com a vigência nova; a congelada e o retrato do
    # comissionamento fechado ficaram como estavam.
    assert await _custos(session, viva) != custos_viva
    assert await _custos(session, congelada) == custos_congelada
    assert await _cache(session, comiss_id) == cache_fechado
    assert await _historico(session, congelada) == []
    assert len(await _historico(session, viva)) == 1


async def test_vigencia_retroativa_nao_mexe_em_congelada(
    client, session, token_sistema, users
):
    comiss_id, congelada, viva = await _cenario_congelado(
        session, users, 9605, 9606
    )
    diaria = await _diaria_de(session, congelada)
    custos_congelada = await _custos(session, congelada)
    custos_viva = await _custos(session, viva)
    cache_fechado = await _cache(session, comiss_id)
    status_antes = await session.scalar(
        select(Comissionamento.status).where(Comissionamento.id == comiss_id)
    )
    assert status_antes == 'fechado'

    # Vigência retroativa: começa em 05/10, antes das duas missões, que já
    # tinham cache calculado com a vigência anterior.
    response = await client.post(
        '/admin/diarias/valores/',
        headers=auth(token_sistema),
        json={
            'grupo_pg': diaria.grupo_pg,
            'grupo_cid': diaria.grupo_cid,
            'valor': float(diaria.valor * 2),
            'data_inicio': '2026-10-05',
        },
    )

    assert response.status_code == HTTPStatus.CREATED, response.text
    viva_depois = await _custos(session, viva)
    assert viva_depois != custos_viva
    assert viva_depois['_meta']['origem'] == 'tarifa'
    assert await _custos(session, congelada) == custos_congelada
    assert await _cache(session, comiss_id) == cache_fechado
    assert await _historico(session, congelada) == []


# ============ Recusa: falta nova (E3) ============


async def test_encurtar_vigencia_que_descobre_viva_400_sem_gravar(
    client, session, token_sistema, users, monkeypatch
):
    user, _ = users
    uid = user.id
    comiss_id = await _comiss(session, uid)
    mid = await _missao(session, 9607, INI, FIM, [(uid, 'c')])
    await recalcular_cache_comiss(comiss_id, session)
    custos_antes = await _custos(session, mid)
    cache_antes = await _cache(session, comiss_id)
    diaria = await _diaria_de(session, mid)
    diaria_id, fim_antes, valor_antes = (
        diaria.id,
        diaria.data_fim,
        diaria.valor,
    )

    response = await _requisitar_recusada(
        client,
        session,
        monkeypatch,
        'PUT',
        f'/admin/diarias/valores/{diaria_id}',
        token_sistema,
        {'data_fim': '2026-10-01', 'valor': float(valor_antes * 2)},
    )

    assert response.status_code == HTTPStatus.BAD_REQUEST, response.text
    mensagem = response.json()['message']
    assert mensagem.startswith(
        'A alteração deixaria missões sem valor vigente:\n- 11GT OM 9607 '
        '(10/10/2026): '
    )
    assert 'Não há diária vigente para CP' in mensagem
    assert 'SÃO PAULO-SP' in mensagem
    # Nada ficou gravado: nem a tabela, nem os caches, nem o histórico.
    diaria = await session.get(DiariaValor, diaria_id)
    await session.refresh(diaria)
    assert diaria.data_fim == fim_antes
    assert diaria.valor == valor_antes
    assert await _custos(session, mid) == custos_antes
    assert await _cache(session, comiss_id) == cache_antes
    assert await _historico(session, mid) == []


async def _cenario_falta_preexistente(session, users):
    """Missão A já sem valor vigente antes da alteração (os dias de 2024
    não têm diária no seed) e missão B plenamente coberta.

    A atravessa a virada de 2024 para 2025: está na janela de qualquer
    alteração da diária aberta que começa em 01/01/2025."""
    user, other = users
    antiga = await _missao(
        session,
        9608,
        date(2024, 12, 30),
        date(2025, 1, 2),
        [(user.id, 'd')],
        calcular=False,
    )
    coberta = await _missao(session, 9609, INI, FIM, [(other.id, 'd')])
    return antiga, coberta


async def test_falta_preexistente_nao_bloqueia_alteracao_nao_relacionada(
    client, session, token_sistema, users
):
    antiga, coberta = await _cenario_falta_preexistente(session, users)
    custos_coberta = await _custos(session, coberta)
    diaria = await _diaria_de(session, coberta)

    response = await client.put(
        f'/admin/diarias/valores/{diaria.id}',
        headers=auth(token_sistema),
        json={'valor': float(diaria.valor * 2)},
    )

    assert response.status_code == HTTPStatus.OK, response.text
    # A que já tinha a falta fica como está; a outra é recalculada.
    assert await _custos(session, antiga) == {}
    assert await _historico(session, antiga) == []
    assert await _custos(session, coberta) != custos_coberta


async def test_servico_lista_missoes_com_falta_preexistente(session, users):
    antiga, coberta = await _cenario_falta_preexistente(session, users)
    diaria = await _diaria_de(session, coberta)
    diaria_id = diaria.id
    referencias_antes = await fotografar_caches_custo(session)
    diaria.valor *= 2
    await session.flush()

    resultado = await recalcular_custos_missoes(
        date(2025, 1, 1),
        None,
        session,
        referencias_antes=referencias_antes,
    )

    assert resultado['missoes'] == 1
    (item,) = resultado['sem_referencia']
    assert item['missao_id'] == antiga
    assert item['mensagens']
    assert all('Não há diária vigente para' in m for m in item['mensagens'])
    assert await session.get(DiariaValor, diaria_id) is not None


async def test_falta_nova_bloqueia_e_lista_so_as_missoes_com_falta_nova(
    client, session, token_sistema, users, monkeypatch
):
    antiga, coberta = await _cenario_falta_preexistente(session, users)
    custos_coberta = await _custos(session, coberta)
    diaria = await _diaria_de(session, coberta)

    response = await _requisitar_recusada(
        client,
        session,
        monkeypatch,
        'PUT',
        f'/admin/diarias/valores/{diaria.id}',
        token_sistema,
        {'data_fim': '2026-10-01'},
    )

    assert response.status_code == HTTPStatus.BAD_REQUEST, response.text
    mensagem = response.json()['message']
    # A missão de 2024 já estava descoberta e não entra na lista.
    assert '- 11GT OM 9609 (10/10/2026)' in mensagem
    assert '9608' not in mensagem
    assert await _custos(session, coberta) == custos_coberta
    assert await _custos(session, antiga) == {}


async def test_falta_antiga_e_nova_na_mesma_missao_lista_so_a_nova(
    client, session, token_sistema, users, monkeypatch
):
    """A missão tem pernoites em 2024 (falta que já existia) e em
    outubro de 2026 (falta que a alteração cria): o 400 traz só a nova."""
    user, other = users
    uid, oid = user.id, other.id
    mista = await _missao(
        session,
        9612,
        date(2024, 12, 30),
        date(2024, 12, 31),
        [(uid, 'd')],
        calcular=False,
    )
    missao = await session.get(FragMis, mista)
    missao.regres = datetime.combine(FIM, time(18))
    session.add(
        PernoiteFragFactory(
            frag_id=mista,
            cidade_id=3550308,
            data_ini=INI,
            data_fim=FIM,
            acrec_desloc=False,
            meia_diaria=False,
            obs='',
        )
    )
    coberta = await _missao(session, 9613, INI, FIM, [(oid, 'd')])
    diaria = await _diaria_de(session, coberta)

    response = await _requisitar_recusada(
        client,
        session,
        monkeypatch,
        'PUT',
        f'/admin/diarias/valores/{diaria.id}',
        token_sistema,
        {'data_fim': '2026-10-01'},
    )

    assert response.status_code == HTTPStatus.BAD_REQUEST, response.text
    linha = next(
        item
        for item in response.json()['message'].split('\n- ')
        if item.startswith('11GT OM 9612')
    )
    # Só o período novo: a falta de 30/12/2024 já existia.
    assert linha.endswith('(grupo de cidade 1) em 10/10/2026 a 11/10/2026')
    assert ', ' not in linha.rsplit('(grupo de cidade 1)', 1)[1]


async def test_recalculo_sem_mudanca_de_total_nao_grava_historico(
    client, session, token_sistema, users
):
    """A missão é recalculada (origem `tarifa`), mas o total é o mesmo:
    não há linha de histórico."""
    user, _ = users
    uid = user.id
    mid = await _missao(session, 9614, INI, FIM, [(uid, 'd')])
    antes = await _custos(session, mid)
    diaria = await _diaria_de(session, mid)

    # Só o fim da vigência muda (continua cobrindo a missão).
    response = await client.put(
        f'/admin/diarias/valores/{diaria.id}',
        headers=auth(token_sistema),
        json={'data_fim': '2030-12-31'},
    )

    assert response.status_code == HTTPStatus.OK, response.text
    depois = await _custos(session, mid)
    assert depois['_meta']['origem'] == 'tarifa'
    assert depois['totais'] == antes['totais']
    assert await _historico(session, mid) == []


async def test_sem_referencia_chega_na_mensagem_da_diaria(
    client, session, token_sistema, users
):
    antiga, coberta = await _cenario_falta_preexistente(session, users)
    diaria = await _diaria_de(session, coberta)

    response = await client.put(
        f'/admin/diarias/valores/{diaria.id}',
        headers=auth(token_sistema),
        json={'valor': float(diaria.valor * 2)},
    )

    assert response.status_code == HTTPStatus.OK, response.text
    mensagem = response.json()['message']
    assert mensagem.startswith('Valor de diária atualizado com sucesso')
    assert (
        '\nMissões que continuam sem valor vigente (não recalculadas):\n'
        '- 11GT OM 9608 (30/12/2024): Não há diária vigente para'
    ) in mensagem
    assert '9609' not in mensagem


async def test_sem_referencia_chega_na_mensagem_do_soldo(
    client, session, token_sistema, users
):
    user, _ = users
    uid = user.id
    soldo = Soldo(
        pg='tb',
        valor=15000.00,
        data_inicio=date(2026, 1, 1),
        data_fim=date(2026, 6, 30),
    )
    session.add(soldo)
    await session.flush()
    soldo_id = soldo.id
    # Os dias de 30 e 31/12/2025 não têm soldo `tb`: falta que já existia.
    await _missao(
        session,
        9615,
        date(2025, 12, 30),
        date(2026, 1, 2),
        [(uid, 'g')],
        calcular=False,
        p_g='tb',
    )

    response = await client.put(
        f'/admin/soldos/{soldo_id}',
        headers=auth(token_sistema),
        json={'valor': 16000.00},
    )

    assert response.status_code == HTTPStatus.OK, response.text
    mensagem = response.json()['message']
    assert mensagem.startswith('Soldo atualizado com sucesso')
    assert (
        '\nMissões que continuam sem valor vigente (não recalculadas):\n'
        '- 11GT OM 9615 (30/12/2025): Não há soldo vigente para TB em '
        '30/12/2025 a 31/12/2025'
    ) in mensagem


async def test_mensagem_sem_referencia_identifica_a_org_da_missao():
    itens = [
        {
            'missao_id': n,
            'uae': uae,
            'tipo_doc': 'om',
            'n_doc': str(n),
            'afast': datetime(2026, 10, 10, 8),
            'mensagens': ['- Não há diária'],
        }
        for n, uae in ((1, '11gt'), (2, '1gt'))
    ]

    linhas = mensagem_sem_referencia({'sem_referencia': itens}).split('\n')

    assert linhas[2:] == [
        '- 11GT OM 1 (10/10/2026): Não há diária',
        '- 1GT OM 2 (10/10/2026): Não há diária',
    ]


async def test_mensagem_sem_referencia_limita_a_20():
    itens = [
        {
            'missao_id': n,
            'uae': '11gt',
            'tipo_doc': 'om',
            'n_doc': str(n),
            'afast': datetime(2026, 10, 10, 8),
            'mensagens': ['- Não há diária'],
        }
        for n in range(23)
    ]
    linhas = mensagem_sem_referencia({'sem_referencia': itens}).split('\n')
    assert linhas[1] == (
        'Missões que continuam sem valor vigente (não recalculadas):'
    )
    assert len(linhas) == 2 + 20 + 1
    assert linhas[-1] == '- … e mais 3 missões'
    assert not mensagem_sem_referencia({'sem_referencia': []})


async def test_recalculo_faz_flush_unico_independente_do_numero_de_missoes(
    session, users, monkeypatch
):
    """O histórico fica pendente e um único flush grava tudo: o número de
    flushes (inclusive os automáticos) não cresce com as missões."""
    user, _ = users
    uid = user.id
    await _comiss(session, uid)
    flushes = []
    original = session.sync_session.flush

    def flush_espiao(*args, **kwargs):
        flushes.append(1)
        return original(*args, **kwargs)

    monkeypatch.setattr(session.sync_session, 'flush', flush_espiao)

    contagens = []
    for lote, quantas in enumerate((3, 3)):
        ids = [
            await _missao(
                session, 9620 + lote * 10 + n, INI, FIM, [(uid, 'c')]
            )
            for n in range(quantas)
        ]
        diaria = await _diaria_de(session, ids[0])
        referencias_antes = await fotografar_caches_custo(session)
        diaria.valor *= 2
        await session.flush()
        flushes.clear()
        resultado = await recalcular_custos_missoes(
            INI, FIM, session, referencias_antes=referencias_antes
        )
        contagens.append((resultado['missoes'], len(flushes)))
    (missoes_1, flushes_1), (missoes_2, flushes_2) = contagens
    assert (missoes_1, missoes_2) == (3, 6)
    assert flushes_2 == flushes_1


async def test_recusa_lista_ate_20_missoes(
    client, session, token_sistema, users, monkeypatch
):
    user, _ = users
    uid = user.id
    ids = [
        await _missao(session, 9700 + n, INI, FIM, [(uid, 'd')])
        for n in range(22)
    ]
    diaria = await _diaria_de(session, ids[0])

    response = await _requisitar_recusada(
        client,
        session,
        monkeypatch,
        'PUT',
        f'/admin/diarias/valores/{diaria.id}',
        token_sistema,
        {'data_fim': '2026-10-01'},
    )

    assert response.status_code == HTTPStatus.BAD_REQUEST, response.text
    linhas = response.json()['message'].split('\n')
    assert linhas[0] == 'A alteração deixaria missões sem valor vigente:'
    assert len(linhas) == 1 + 20 + 1
    assert linhas[-1] == '- … e mais 2 missões'
    assert all(linha.startswith('- 11GT OM ') for linha in linhas[1:-1])


async def test_encurtar_vigencia_diaria_recalcula_uniao_antigo_e_novo(
    client, session, token_sistema, users, monkeypatch
):
    """A janela da edição cobre o intervalo antigo e o novo.

    Encurtar a vigência deixa descoberta a missão que só estava no trecho
    antigo (depois do novo fim); com a janela apenas do intervalo novo ela
    não seria vista e a edição passaria."""
    user, _ = users
    uid = user.id
    em_novembro = await _missao(
        session, 9610, date(2026, 11, 10), date(2026, 11, 12), [(uid, 'd')]
    )
    diaria = await _diaria_de(session, em_novembro)
    diaria_id = diaria.id
    # A vigência do seed vira fechada em 31/12/2026 e outra a sucede.
    diaria.data_fim = date(2026, 12, 31)
    session.add(
        DiariaValorFactory(
            grupo_pg=diaria.grupo_pg,
            grupo_cid=diaria.grupo_cid,
            valor=diaria.valor,
            data_inicio=date(2027, 1, 1),
            data_fim=None,
        )
    )
    await session.flush()
    custos_antes = await _custos(session, em_novembro)

    response = await _requisitar_recusada(
        client,
        session,
        monkeypatch,
        'PUT',
        f'/admin/diarias/valores/{diaria_id}',
        token_sistema,
        {'data_fim': '2026-10-01'},
    )

    assert response.status_code == HTTPStatus.BAD_REQUEST, response.text
    assert '9610 (10/11/2026)' in response.json()['message']
    assert await _custos(session, em_novembro) == custos_antes


async def test_encurtar_soldo_recalcula_o_trecho_antigo(
    client, session, token_sistema, users, monkeypatch
):
    """Soldo: a janela é o delta entre o fim antigo e o novo, que cobre a
    missão do trecho que deixou de ter soldo."""
    user, _ = users
    uid = user.id
    soldo = Soldo(
        pg='tb',
        valor=15000.00,
        data_inicio=date(2026, 1, 1),
        data_fim=date(2026, 6, 30),
    )
    session.add(soldo)
    await session.flush()
    soldo_id = soldo.id
    await _missao(
        session,
        9611,
        date(2026, 6, 20),
        date(2026, 6, 23),
        [(uid, 'g')],
        p_g='tb',
    )

    response = await _requisitar_recusada(
        client,
        session,
        monkeypatch,
        'PUT',
        f'/admin/soldos/{soldo_id}',
        token_sistema,
        {'data_fim': '2026-06-15'},
    )

    assert response.status_code == HTTPStatus.BAD_REQUEST, response.text
    assert '9611 (20/06/2026)' in response.json()['message']


# ============ Concorrência (sessões independentes, com commit) ============


async def test_fechamento_concorrente_nao_deixa_tarifa_mexer_na_missao(
    session,
):
    """Fechamento que commita enquanto a tarifa espera a comissão (E2).

    A lista de congeladas lida antes do lock da comissão não vê o
    fechamento ainda não confirmado. A tarifa precisa relê-la depois do
    lock: a missão e o `cache_calc` do comissionamento fechado ficam
    intactos, e nenhum histórico de tarifa é gravado para ela."""
    engine = session.bind.engine
    async with AsyncSession(engine, expire_on_commit=False) as setup:
        user = UserFactory()
        setup.add(user)
        await setup.flush()
        uid = user.id
        cid = await _comiss(setup, uid)
        mid = await _missao(setup, 9801, INI, FIM, [(uid, 'c')])
        await recalcular_cache_comiss(cid, setup)
        diaria = await _diaria_de(setup, mid)
        ref_id, valor_original = diaria.id, diaria.valor
        await setup.commit()
    custos_antes = cache_antes = None
    tasks = []
    try:
        async with AsyncSession(engine) as leitor:
            custos_antes = await _custos(leitor, mid)
            cache_antes = await _cache(leitor, cid)
        async with (
            AsyncSession(engine, expire_on_commit=False) as fechador,
            AsyncSession(engine, expire_on_commit=False) as tarifa,
            AsyncSession(engine) as observer,
        ):
            try:
                pid_fechador, pid_tarifa = (
                    await pid(fechador),
                    await pid(tarifa),
                )
                ator = await tarifa.get(User, uid)

                # O fechador trava a comissão e a fecha, sem confirmar.
                await bloquear_comissionamentos([cid], fechador)
                alvo = await fechador.get(Comissionamento, cid)
                alvo.status = 'fechado'
                await fechador.flush()

                tasks.append(
                    escrita := asyncio.create_task(
                        update_diaria_valor(
                            ref_id,
                            DiariaValorUpdate(valor=valor_original * 2),
                            tarifa,
                            ator,
                        )
                    )
                )
                assert await aguardar_lock(
                    observer,
                    escrita,
                    pid=pid_tarifa,
                    bloqueador=pid_fechador,
                    tabela=Comissionamento.__table__.fullname,
                ), 'A tarifa não esperou a comissão'

                await fechador.commit()
                async with asyncio.timeout(15):
                    (resultado,) = await asyncio.gather(
                        escrita, return_exceptions=True
                    )
            finally:
                await encerrar(tasks)
        assert not isinstance(resultado, BaseException), repr(resultado)
        async with AsyncSession(engine) as check:
            assert await _custos(check, mid) == custos_antes
            assert await _historico(check, mid) == []
            comiss_db = await check.get(Comissionamento, cid)
            assert comiss_db.status == 'fechado'
            assert comiss_db.cache_calc == cache_antes
            ref = await check.get(DiariaValor, ref_id)
            assert ref.valor == valor_original * 2
    finally:
        async with AsyncSession(engine) as s:
            ref = await s.get(DiariaValor, ref_id)
            ref.valor = valor_original
            mids = list(
                await s.scalars(
                    select(UserFrag.frag_id).where(UserFrag.user_id == uid)
                )
            )
            await s.execute(
                delete(CustoHistorico).where(
                    or_(
                        CustoHistorico.user_id == uid,
                        CustoHistorico.missao_id.in_(mids),
                    )
                )
            )
            await s.execute(
                delete(UserActionLog).where(UserActionLog.user_id == uid)
            )
            for cls in (PernoiteFrag, UserFrag, FragEtiqueta):
                await s.execute(delete(cls).where(cls.frag_id.in_(mids)))
            await s.execute(delete(FragMis).where(FragMis.id.in_(mids)))
            await s.execute(
                delete(Comissionamento).where(Comissionamento.user_id == uid)
            )
            await s.execute(delete(User).where(User.id == uid))
            await s.commit()


# Vigência descartável das rotas de criar e excluir: chave sem nenhuma outra
# faixa no seed (nada a auto-fechar, nada sobreposto) e período no passado,
# onde não há missão (a rota chega ao fim sem recusar nem recalcular nada).
CHAVE_DIARIA = {'grupo_pg': 99, 'grupo_cid': 99}
CHAVE_SOLDO = {'pg': 'tb'}
DESCARTAVEL_INI, DESCARTAVEL_FIM = date(1990, 1, 1), date(1990, 12, 31)


@pytest.mark.parametrize('operacao', ['criar', 'alterar', 'excluir'])
@pytest.mark.parametrize('tabela', ['diaria', 'soldo'])
async def test_tarifa_espera_gravacao_de_missao_em_curso(
    session, tabela, operacao
):
    """O lock das rotas de tarifa é exclusivo (TI-1).

    Uma gravação de missão em curso segura o lock compartilhado das
    referências (`bloquear_referencias_custo`, como `bloquear_missoes`).
    A rota de tarifa (criar, alterar ou excluir) precisa esperá-la: se
    pegasse o lock compartilhado, ou nenhum, ela mudaria a tarifa no meio da
    gravação. O lock é a primeira instrução das seis rotas, antes de
    qualquer validação, então criar e excluir usam uma vigência descartável
    só para a rota concluir com sucesso depois da espera.
    """
    engine = session.bind.engine
    diaria = tabela == 'diaria'
    modelo = DiariaValor if diaria else Soldo
    chave = CHAVE_DIARIA if diaria else CHAVE_SOLDO
    async with AsyncSession(engine, expire_on_commit=False) as setup:
        user = UserFactory()
        setup.add(user)
        if operacao != 'alterar':
            # Premissa do caso: a chave descartável não tem faixa nenhuma
            # (nem do seed). Se tiver, falha aqui, antes de tocar em dado.
            faixas = await setup.scalar(
                select(func.count())
                .select_from(modelo)
                .where(*(getattr(modelo, k) == v for k, v in chave.items()))
            )
            assert faixas == 0, f'a chave {chave} já tem {faixas} faixa(s)'
        if operacao == 'excluir':
            descartavel = modelo(
                **chave,
                valor=Decimal('100.00'),
                data_inicio=DESCARTAVEL_INI,
                data_fim=DESCARTAVEL_FIM,
            )
            setup.add(descartavel)
        await setup.commit()
        uid = user.id
        if operacao == 'excluir':
            descartavel_id = descartavel.id
    tasks = []
    try:
        async with (
            AsyncSession(engine, expire_on_commit=False) as missao,
            AsyncSession(engine, expire_on_commit=False) as tarifa,
            AsyncSession(engine) as observer,
        ):
            try:
                pid_missao, pid_tarifa = await pid(missao), await pid(tarifa)
                ator = await tarifa.get(User, uid)
                if operacao == 'criar' and diaria:
                    rota = create_diaria_valor(
                        DiariaValorCreate(
                            **chave,
                            valor=Decimal('100.00'),
                            data_inicio=DESCARTAVEL_INI,
                            data_fim=DESCARTAVEL_FIM,
                        ),
                        tarifa,
                        ator,
                    )
                elif operacao == 'criar':
                    rota = create_soldo(
                        SoldoCreate(
                            **chave,
                            valor=Decimal('100.00'),
                            data_inicio=DESCARTAVEL_INI,
                            data_fim=DESCARTAVEL_FIM,
                        ),
                        tarifa,
                        ator,
                    )
                elif operacao == 'excluir' and diaria:
                    rota = delete_diaria_valor(descartavel_id, tarifa, ator)
                elif operacao == 'excluir':
                    rota = delete_soldo(descartavel_id, tarifa, ator)
                else:
                    ref = await tarifa.scalar(
                        select(modelo)
                        .where(modelo.data_fim.is_(None))
                        .order_by(modelo.id)
                        .limit(1)
                    )
                    # Mesmo valor: a rota pega o lock e grava sem mudar nada.
                    if diaria:
                        rota = update_diaria_valor(
                            ref.id,
                            DiariaValorUpdate(valor=ref.valor),
                            tarifa,
                            ator,
                        )
                    else:
                        rota = update_soldo(
                            ref.id, SoldoUpdate(valor=ref.valor), tarifa, ator
                        )
                await bloquear_referencias_custo(missao)
                tasks.append(escrita := asyncio.create_task(rota))
                assert await aguardar_lock(
                    observer,
                    escrita,
                    pid=pid_tarifa,
                    bloqueador=pid_missao,
                    advisory=(NAMESPACE_LOCK_REFERENCIAS, 0),
                ), 'A tarifa não esperou a gravação de missão'
                await missao.rollback()
                async with asyncio.timeout(15):
                    (resultado,) = await asyncio.gather(
                        escrita, return_exceptions=True
                    )
            finally:
                await encerrar(tasks)
        assert not isinstance(resultado, BaseException), repr(resultado)
    finally:
        async with AsyncSession(engine) as s:
            await s.execute(
                delete(UserActionLog).where(UserActionLog.user_id == uid)
            )
            await s.execute(delete(User).where(User.id == uid))
            await s.execute(
                delete(modelo).where(
                    *(getattr(modelo, k) == v for k, v in chave.items()),
                    modelo.data_inicio == DESCARTAVEL_INI,
                )
            )
            await s.commit()
