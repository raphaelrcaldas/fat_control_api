"""Pau de Sebo — GET /estatistica/sebo/.

É um ranking de horas voadas REAIS: o que define simulador é a missão
(`Missao.is_simulador`), não a aeronave nem a linha de esforço. Uma sessão
de simulador não soma horas, não conta como último voo (DSV) e não sobe
ninguém no ranking.

DSV e validade dos cartões são estado atual: só valem no ano corrente. Num
ano anterior a resposta traz só o último voo daquele ano e as horas, e só
lista quem voou naquele ano.
"""

from datetime import date, time
from http import HTTPStatus

import pytest
from sqlalchemy import func, select

from fcontrol_api.models.aeromedica.cartoes import CartaoSaude
from fcontrol_api.models.estatistica.etapa import Etapa, Missao, TripEtapa
from fcontrol_api.models.shared.aeronaves import Aeronave
from tests.factories import TripFactory, UserFactory

pytestmark = pytest.mark.anyio

URL = '/estatistica/sebo/'
ANO = 2025


def _auth(token):
    return {'Authorization': f'Bearer {token}'}


async def _tripulante(session, *, uae='11gt', oper='op'):
    user = UserFactory(unidade=uae)
    session.add(user)
    await session.flush()
    trip = TripFactory(user_id=user.id, func='pil', oper=oper, uae=uae)
    session.add(trip)
    await session.flush()
    return trip


async def _voo(
    session, trip, *, data, arr, simulador=False, uae='11gt', func_bordo='1P'
):
    """Missão de uma etapa (decolagem 10:00) com o tripulante a bordo.

    `tvoo` é computado de dep/arr: 12:30 → 150 min.
    """
    missao = Missao(titulo=None, obs=None, uae=uae, is_simulador=simulador)
    session.add(missao)
    await session.flush()
    etapa = Etapa(
        missao_id=missao.id,
        obs=None,
        data=data,
        origem='SBGL',
        destino='SBGL',
        dep=time(10, 0),
        arr=arr,
        anv='2850',
        pousos=1,
        tow=None,
        pax=None,
        carga=None,
        comb=None,
        lub=None,
        nivel=None,
        sagem=True,
        parte1=True,
    )
    session.add(etapa)
    await session.flush()
    session.add(
        TripEtapa(
            etapa_id=etapa.id,
            func='pil',
            func_bordo=func_bordo,
            trip_id=trip.id,
        )
    )
    await session.flush()


async def _resposta(client, token, **params):
    return await client.get(
        URL, params={'func': 'pil', 'ano': ANO, **params}, headers=_auth(token)
    )


async def _get(client, token, **params):
    resp = await _resposta(client, token, **params)
    assert resp.status_code == HTTPStatus.OK
    return resp.json()['data']


def _horas(itens, trip):
    return {i['trip_id']: i['voo']['h_ano'] for i in itens}[trip.id]


@pytest.fixture
async def frota(session):
    session.add(Aeronave(matricula='2850', active=True, sit='DI', obs=None))
    await session.flush()


async def test_simulador_nao_soma_horas_nem_conta_como_ultimo_voo(
    client, session, token, frota
):
    """Quem só voou simulador fica com 0h, sem último voo, e abaixo de
    quem voou de verdade — mesmo com mais horas de simulador (480 min
    contra 150 reais + 300 de simulador) e com id menor, então a ordem só
    sai certa se o simulador ficar fora e `h_ano` mandar no desempate. A
    sessão de simulador mais recente não encurta o DSV de quem voou real.

    DSV é estado atual, então consulta o ano corrente com voos até hoje.
    Em 1º de janeiro os dois voos caem no mesmo dia e só a parte do
    ranking e das horas segue provada."""
    # `dsv` é contado pelo relógio do banco (current_date); o container da
    # api roda em UTC, então `date.today()` poderia divergir em 1 dia.
    hoje = await session.scalar(select(func.current_date()))
    jan1 = date(hoje.year, 1, 1)
    so_sim = await _tripulante(session)
    real = await _tripulante(session)
    await _voo(session, real, data=jan1, arr=time(12, 30))
    await _voo(session, real, data=hoje, arr=time(15, 0), simulador=True)
    await _voo(session, so_sim, data=hoje, arr=time(18, 0), simulador=True)
    await session.commit()

    data = await _get(client, token, ano=hoje.year)

    por_trip = {i['trip_id']: i['voo'] for i in data}
    assert por_trip[real.id] == {
        'h_ano': 150,
        'dsv': (hoje - jan1).days,
        'data_ult_voo': jan1.isoformat(),
    }
    assert por_trip[so_sim.id] == {
        'h_ano': 0,
        'dsv': None,
        'data_ult_voo': None,
    }
    ranking = [i['trip_id'] for i in data]
    assert ranking.index(real.id) < ranking.index(so_sim.id)


async def test_ano_anterior_sem_dsv_nem_cartoes(client, session, token, frota):
    """Num ano anterior DSV e cartões ficam vazios: a validade de hoje
    não pode aparecer como se fosse daquele ano. No ano corrente o mesmo
    tripulante (ativo, listado mesmo com 0h) traz o cartão — prova que o
    vazio vem do ano, não de um join perdido."""
    hoje = await session.scalar(select(func.current_date()))
    trip = await _tripulante(session)
    session.add(
        CartaoSaude(
            user_id=trip.user_id,
            cemal=date(ANO + 5, 1, 1),
            tovn=None,
            imae=None,
            prontuario=None,
        )
    )
    await _voo(session, trip, data=date(ANO, 3, 10), arr=time(12, 30))
    await session.commit()

    item = {i['trip_id']: i for i in await _get(client, token)}[trip.id]

    assert item['voo']['dsv'] is None
    assert set(item['cartoes'].values()) == {None}

    corrente = await _get(client, token, ano=hoje.year)
    item = {i['trip_id']: i for i in corrente}[trip.id]

    assert item['cartoes']['cemal'] == f'{ANO + 5}-01-01'


async def test_ano_anterior_ultimo_voo_e_o_daquele_ano(
    client, session, token, frota
):
    """O último voo de um ano anterior é o último dentro dele, mesmo
    havendo voo mais recente em ano posterior."""
    trip = await _tripulante(session)
    await _voo(session, trip, data=date(ANO, 3, 10), arr=time(12, 30))
    await _voo(session, trip, data=date(ANO, 11, 20), arr=time(12, 30))
    await _voo(session, trip, data=date(ANO + 1, 2, 1), arr=time(12, 30))
    await session.commit()

    item = {i['trip_id']: i for i in await _get(client, token)}[trip.id]

    assert item['voo']['data_ult_voo'] == f'{ANO}-11-20'


async def test_ano_anterior_simulador_nao_conta_como_ultimo_voo(
    client, session, token, frota
):
    """Sessão de simulador mais recente no ano não vira o último voo."""
    trip = await _tripulante(session)
    await _voo(session, trip, data=date(ANO, 3, 10), arr=time(12, 30))
    await _voo(
        session, trip, data=date(ANO, 5, 20), arr=time(15, 0), simulador=True
    )
    await session.commit()

    item = {i['trip_id']: i for i in await _get(client, token)}[trip.id]

    assert item['voo']['data_ult_voo'] == f'{ANO}-03-10'


async def test_ano_anterior_so_lista_quem_voou_naquele_ano(
    client, session, token, frota
):
    """Num ano anterior, o ativo sem voo real naquele ano (chegou depois,
    ou só voou simulador) fica fora; no ano corrente, o ativo sem voo
    continua listado com 0h."""
    hoje = await session.scalar(select(func.current_date()))
    voou = await _tripulante(session)
    chegou_depois = await _tripulante(session)
    so_sim = await _tripulante(session)
    await _voo(session, voou, data=date(ANO, 3, 10), arr=time(12, 30))
    await _voo(
        session, chegou_depois, data=date(ANO + 1, 2, 1), arr=time(12, 30)
    )
    await _voo(
        session,
        so_sim,
        data=date(ANO, 5, 20),
        arr=time(12, 30),
        simulador=True,
    )
    await session.commit()

    ids = {i['trip_id'] for i in await _get(client, token)}

    assert voou.id in ids
    assert chegou_depois.id not in ids
    assert so_sim.id not in ids

    corrente = {i['trip_id'] for i in await _get(client, token, ano=hoje.year)}

    assert {voou.id, chegou_depois.id, so_sim.id} <= corrente


async def test_so_tripulantes_da_org_ativa(client, session, token, frota):
    """Rota sem gate (o FatBird a chama com token de tripulante sem role):
    o escopo por `Tripulante.uae` é a única barreira — o roster e os
    cartões de outra unidade não podem aparecer."""
    nosso = await _tripulante(session)
    alheio = await _tripulante(session, uae='1gt')
    await _voo(session, nosso, data=date(ANO, 3, 10), arr=time(12, 30))
    await _voo(
        session, alheio, data=date(ANO, 3, 10), arr=time(12, 30), uae='1gt'
    )
    await session.commit()

    ids = {i['trip_id'] for i in await _get(client, token)}

    assert nosso.id in ids
    assert alheio.id not in ids


async def test_pos_filtra_horas_sem_tirar_o_tripulante(
    client, session, token, frota
):
    """`pos` recorta as etapas que somam, não quem aparece: no ano
    corrente a etapa voada como 1P não conta para `IN`, e o tripulante
    ativo segue listado com 0h. Num ano anterior ele sai, porque não voou
    naquele recorte."""
    hoje = await session.scalar(select(func.current_date()))
    trip = await _tripulante(session)
    await _voo(session, trip, data=date(hoje.year, 1, 1), arr=time(12, 30))
    await _voo(session, trip, data=date(ANO, 3, 10), arr=time(12, 30))
    await session.commit()

    corrente = {'ano': hoje.year}
    assert _horas(await _get(client, token, pos='IN', **corrente), trip) == 0
    assert _horas(await _get(client, token, pos='1P', **corrente), trip) == 150
    anterior = {i['trip_id'] for i in await _get(client, token, pos='IN')}
    assert trip.id not in anterior


async def test_piloto_como_o3_so_soma_quando_pedido(
    client, session, token, frota
):
    """Sem `pos`, a API usa as posições da função pelo catálogo, menos o
    O3 de piloto; `pos=O3` soma só ele."""
    trip = await _tripulante(session)
    await _voo(session, trip, data=date(ANO, 3, 10), arr=time(12, 30))
    await _voo(
        session, trip, data=date(ANO, 3, 11), arr=time(11, 0), func_bordo='O3'
    )
    await session.commit()

    assert _horas(await _get(client, token), trip) == 150
    assert _horas(await _get(client, token, pos='O3'), trip) == 60
    assert _horas(await _get(client, token, pos=['1P', 'O3']), trip) == 210


async def test_pos_de_outra_funcao_responde_422(client, token, frota):
    resp = await _resposta(client, token, pos=['1P', 'MC'])

    assert resp.status_code == HTTPStatus.UNPROCESSABLE_ENTITY
    assert 'MC' in resp.json()['message']


async def test_oper_filtra_tripulantes(client, session, token, frota):
    operacional = await _tripulante(session, oper='op')
    instrutor = await _tripulante(session, oper='in')
    aluno = await _tripulante(session, oper='al')
    for trip in (operacional, instrutor, aluno):
        await _voo(session, trip, data=date(ANO, 3, 10), arr=time(12, 30))
    await session.commit()

    ids = {i['trip_id'] for i in await _get(client, token, oper=['in', 'al'])}

    assert instrutor.id in ids
    assert aluno.id in ids
    assert operacional.id not in ids


async def test_oper_invalido_responde_422(client, token, frota):
    resp = await _resposta(client, token, oper='xx')

    assert resp.status_code == HTTPStatus.UNPROCESSABLE_ENTITY


async def test_inativo_que_voou_no_ano_aparece(client, session, token, frota):
    """Inativo continua no ranking do ano em que voou, com as horas
    reais daquele ano e marcado como inativo para a tela distingui-lo."""
    trip = await _tripulante(session)
    ativo = await _tripulante(session)
    trip.active = False
    await session.flush()
    await _voo(session, trip, data=date(ANO, 3, 10), arr=time(12, 30))
    await _voo(session, ativo, data=date(ANO, 4, 10), arr=time(11, 0))
    await session.commit()

    data = await _get(client, token)

    assert _horas(data, trip) == 150
    por_trip = {i['trip_id']: i['active'] for i in data}
    assert por_trip[trip.id] is False
    assert por_trip[ativo.id] is True


async def test_inativo_que_voou_no_ano_corrente_aparece(
    client, session, token, frota
):
    """No ano corrente o filtro não é "voou", é "ativo ou voou": o inativo
    com voo real no ano entra, com as horas e `active: false`, ao lado do
    ativo. Se a regra virar só "ativo", ele some."""
    hoje = await session.scalar(select(func.current_date()))
    jan1 = date(hoje.year, 1, 1)
    trip = await _tripulante(session)
    ativo = await _tripulante(session)
    trip.active = False
    await session.flush()
    await _voo(session, trip, data=jan1, arr=time(12, 30))
    await _voo(session, ativo, data=jan1, arr=time(11, 0))
    await session.commit()

    data = await _get(client, token, ano=hoje.year)

    assert _horas(data, trip) == 150
    por_trip = {i['trip_id']: i['active'] for i in data}
    assert por_trip[trip.id] is False
    assert por_trip[ativo.id] is True


async def test_inativo_sem_voo_no_ano_nao_aparece(
    client, session, token, frota
):
    """Inativo que só voou em outro ano, nunca voou ou só voou simulador
    fica fora, enquanto o ativo sem voo segue listado com 0h.

    Consulta o ano corrente de propósito: num ano anterior ninguém sem voo
    aparece, ativo ou inativo, e o caso não distinguiria o inativo. Só no
    ano corrente, onde o ativo entra com 0h, a ausência prova a regra."""
    hoje = await session.scalar(select(func.current_date()))
    outro_ano = await _tripulante(session)
    nunca = await _tripulante(session)
    so_sim = await _tripulante(session)
    ativo_sem_voo = await _tripulante(session)
    for trip in (outro_ano, nunca, so_sim):
        trip.active = False
    await session.flush()
    await _voo(session, outro_ano, data=date(ANO, 3, 10), arr=time(12, 30))
    await _voo(
        session,
        so_sim,
        data=date(hoje.year, 1, 1),
        arr=time(12, 30),
        simulador=True,
    )
    await session.commit()

    ids = {i['trip_id'] for i in await _get(client, token, ano=hoje.year)}

    assert ativo_sem_voo.id in ids
    assert outro_ano.id not in ids
    assert nunca.id not in ids
    assert so_sim.id not in ids


async def test_inativo_que_so_voou_como_o3_aparece_so_com_pos_o3(
    client, session, token, frota
):
    """ "Voou no ano" usa as mesmas posições das horas: O3 de piloto fica
    fora por padrão e entra com `pos=O3`."""
    trip = await _tripulante(session)
    trip.active = False
    await session.flush()
    await _voo(
        session, trip, data=date(ANO, 3, 10), arr=time(11, 0), func_bordo='O3'
    )
    await session.commit()

    ids = {i['trip_id'] for i in await _get(client, token)}

    assert trip.id not in ids
    assert _horas(await _get(client, token, pos='O3'), trip) == 60


async def test_inativo_que_so_voou_como_o3_no_ano_corrente(
    client, session, token, frota
):
    """No ano corrente, o inativo cujo único voo foi como O3 fica fora por
    padrão e entra com `pos=O3`, com as horas dessa posição."""
    hoje = await session.scalar(select(func.current_date()))
    trip = await _tripulante(session)
    trip.active = False
    await session.flush()
    await _voo(
        session,
        trip,
        data=date(hoje.year, 1, 1),
        arr=time(11, 0),
        func_bordo='O3',
    )
    await session.commit()

    corrente = {'ano': hoje.year}
    ids = {i['trip_id'] for i in await _get(client, token, **corrente)}

    assert trip.id not in ids
    assert _horas(await _get(client, token, pos='O3', **corrente), trip) == 60


async def test_inativo_que_voou_respeita_oper(client, session, token, frota):
    """`oper` filtra também os inativos que voltaram pelas horas do ano."""
    instrutor = await _tripulante(session, oper='in')
    operacional = await _tripulante(session, oper='op')
    instrutor.active = False
    operacional.active = False
    await session.flush()
    await _voo(session, instrutor, data=date(ANO, 3, 10), arr=time(12, 30))
    await _voo(session, operacional, data=date(ANO, 3, 11), arr=time(12, 30))
    await session.commit()

    ids = {i['trip_id'] for i in await _get(client, token, oper=['in'])}

    assert instrutor.id in ids
    assert operacional.id not in ids


def _elegivel(itens):
    return {i['trip_id']: i['elegivel_desadaptacao'] for i in itens}


async def test_dsv_do_aluno_e_do_recorte_o3_nao_desadapta(
    client, session, token, frota
):
    """A regra de recência é a de `services/restricoes`, a mesma da escala:
    aluno (`al`) não desadapta, nem o recorte só de O3. O operacional, sim.
    A isenção do aluno vem da linha, não do filtro `oper`."""
    hoje = await session.scalar(select(func.current_date()))
    op = await _tripulante(session)
    aluno = await _tripulante(session, oper='al')
    await session.commit()

    padrao = _elegivel(await _get(client, token, ano=hoje.year))
    so_o3 = _elegivel(await _get(client, token, ano=hoje.year, pos='O3'))
    com_o3 = _elegivel(
        await _get(client, token, ano=hoje.year, pos=['1P', 'O3'])
    )

    assert padrao[op.id] is True
    assert padrao[aluno.id] is False
    assert so_o3[op.id] is False
    assert com_o3[op.id] is True
    so_alunos = _elegivel(await _get(client, token, ano=hoje.year, oper='al'))
    assert so_alunos == {aluno.id: False}


@pytest.mark.parametrize('funcao', ['oe', 'os'])
async def test_oe3_e_obs_sar_nao_desadaptam(
    client, session, token, frota, funcao
):
    """As funções OE-3 (`oe`) e Obs SAR (`os`) são isentas da recência."""
    hoje = await session.scalar(select(func.current_date()))
    user = UserFactory(unidade='11gt')
    session.add(user)
    await session.flush()
    trip = TripFactory(user_id=user.id, func=funcao, oper='op', uae='11gt')
    session.add(trip)
    await session.commit()

    data = await _get(client, token, func=funcao, ano=hoje.year)

    assert _elegivel(data)[trip.id] is False
