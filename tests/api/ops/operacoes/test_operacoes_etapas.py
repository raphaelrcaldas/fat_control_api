"""Testes de etapas associadas a Operações.

Endpoints: listar associadas, listar candidatas, associar e desassociar.
Foco de segurança: o escopo das candidatas/associáveis vem da MISSÃO
(`Missao.uae`), então etapas de voo de outra unidade não podem ser
associadas — mesmo o admin não enxerga voos de outra org.
"""

from datetime import date, time
from http import HTTPStatus

import pytest

from fcontrol_api.models.estatistica.etapa import Etapa, Missao, TripEtapa
from fcontrol_api.models.shared.aeronaves import Aeronave
from fcontrol_api.models.shared.operacao import OperacaoEtapa
from tests.factories import OperacaoFactory, TripFactory, UserFactory

pytestmark = pytest.mark.anyio


def _auth(token):
    return {'Authorization': f'Bearer {token}'}


async def _missao(session, uae):
    m = Missao(titulo=None, obs=None, uae=uae)
    session.add(m)
    await session.flush()
    return m


async def _etapa(session, missao_id, data, *, anv='2850'):
    etapa = Etapa(
        missao_id=missao_id,
        obs=None,
        data=data,
        origem='SBGL',
        destino='SBBR',
        dep=time(10, 0),
        arr=time(11, 30),
        anv=anv,
        pousos=1,
        tow=None,
        pax=None,
        carga=None,
        comb=None,
        lub=None,
        nivel=None,
        sagem=False,
        parte1=False,
    )
    session.add(etapa)
    await session.flush()
    return etapa


@pytest.fixture
async def aeronave(session):
    av = Aeronave(matricula='2850', active=True, sit='DI', obs=None)
    session.add(av)
    await session.commit()
    return av


@pytest.fixture
async def operacao(session, users):
    user, _ = users
    op = OperacaoFactory(
        created_by=user.id,
        data_inicio=date(2025, 6, 1),
        data_fim=date(2025, 6, 10),
    )
    session.add(op)
    await session.commit()
    await session.refresh(op)
    return op


# --------------------------------------------------------------------------- #
# Candidatas
# --------------------------------------------------------------------------- #
async def test_candidatas_scoped_by_missao_org(
    client, session, aeronave, operacao, token
):
    """Candidatas só trazem etapas de missões da org ativa ('11gt')."""
    m_org = await _missao(session, '11gt')
    m_outra = await _missao(session, '1gt')
    e_org = await _etapa(session, m_org.id, date(2025, 6, 5))
    await _etapa(session, m_outra.id, date(2025, 6, 5))
    await session.commit()

    resp = await client.get(
        f'/ops/operacoes/{operacao.id}/candidatas',
        headers=_auth(token),
    )
    assert resp.status_code == HTTPStatus.OK
    ids = [c['id'] for c in resp.json()['data']]
    assert ids == [e_org.id]


async def test_candidatas_excludes_out_of_period(
    client, session, aeronave, operacao, token
):
    m = await _missao(session, '11gt')
    e_dentro = await _etapa(session, m.id, date(2025, 6, 5))
    await _etapa(session, m.id, date(2025, 12, 31))
    await session.commit()

    resp = await client.get(
        f'/ops/operacoes/{operacao.id}/candidatas',
        headers=_auth(token),
    )
    ids = [c['id'] for c in resp.json()['data']]
    assert ids == [e_dentro.id]


# --------------------------------------------------------------------------- #
# Associar
# --------------------------------------------------------------------------- #
async def test_associar_success(client, session, aeronave, operacao, token):
    m = await _missao(session, '11gt')
    etapa = await _etapa(session, m.id, date(2025, 6, 5))
    await session.commit()

    resp = await client.post(
        f'/ops/operacoes/{operacao.id}/etapas',
        json={'etapa_ids': [etapa.id]},
        headers=_auth(token),
    )
    assert resp.status_code == HTTPStatus.OK
    data = resp.json()['data']
    assert data['associadas'] == 1
    assert data['bloqueadas'] == []

    lst = await client.get(
        f'/ops/operacoes/{operacao.id}/etapas',
        headers=_auth(token),
    )
    assert [e['id'] for e in lst.json()['data']] == [etapa.id]


async def test_associar_rejects_other_org_etapa(
    client, session, aeronave, operacao, token
):
    """Etapa de missão de outra org não é associada (escopo via missão)."""
    m_outra = await _missao(session, '1gt')
    etapa = await _etapa(session, m_outra.id, date(2025, 6, 5))
    await session.commit()

    resp = await client.post(
        f'/ops/operacoes/{operacao.id}/etapas',
        json={'etapa_ids': [etapa.id]},
        headers=_auth(token),
    )
    assert resp.status_code == HTTPStatus.OK
    assert resp.json()['data']['associadas'] == 0


async def test_associar_blocks_etapa_in_other_op(
    client, session, users, aeronave, operacao, token
):
    """Etapa já vinculada a outra operação entra em `bloqueadas`."""
    user, _ = users
    outra_op = OperacaoFactory(
        created_by=user.id,
        data_inicio=date(2025, 6, 1),
        data_fim=date(2025, 6, 10),
    )
    session.add(outra_op)
    await session.flush()

    m = await _missao(session, '11gt')
    etapa = await _etapa(session, m.id, date(2025, 6, 5))
    session.add(OperacaoEtapa(etapa_id=etapa.id, operacao_id=outra_op.id))
    await session.commit()

    resp = await client.post(
        f'/ops/operacoes/{operacao.id}/etapas',
        json={'etapa_ids': [etapa.id]},
        headers=_auth(token),
    )
    data = resp.json()['data']
    assert data['associadas'] == 0
    assert data['bloqueadas'] == [etapa.id]


async def test_associar_viewer_forbidden(
    client, session, aeronave, operacao, oper_viewer_token
):
    m = await _missao(session, '11gt')
    etapa = await _etapa(session, m.id, date(2025, 6, 5))
    await session.commit()

    resp = await client.post(
        f'/ops/operacoes/{operacao.id}/etapas',
        json={'etapa_ids': [etapa.id]},
        headers=_auth(oper_viewer_token),
    )
    assert resp.status_code == HTTPStatus.FORBIDDEN


# --------------------------------------------------------------------------- #
# Desassociar
# --------------------------------------------------------------------------- #
async def test_desassociar_success(client, session, aeronave, operacao, token):
    m = await _missao(session, '11gt')
    etapa = await _etapa(session, m.id, date(2025, 6, 5))
    session.add(OperacaoEtapa(etapa_id=etapa.id, operacao_id=operacao.id))
    await session.commit()

    resp = await client.delete(
        f'/ops/operacoes/{operacao.id}/etapas/{etapa.id}',
        headers=_auth(token),
    )
    assert resp.status_code == HTTPStatus.OK

    lst = await client.get(
        f'/ops/operacoes/{operacao.id}/etapas',
        headers=_auth(token),
    )
    assert lst.json()['data'] == []


async def test_desassociar_not_associated_404(
    client, session, aeronave, operacao, token
):
    m = await _missao(session, '11gt')
    etapa = await _etapa(session, m.id, date(2025, 6, 5))
    await session.commit()

    resp = await client.delete(
        f'/ops/operacoes/{operacao.id}/etapas/{etapa.id}',
        headers=_auth(token),
    )
    assert resp.status_code == HTTPStatus.NOT_FOUND


# --------------------------------------------------------------------------- #
# Pau de sebo do detalhe
# --------------------------------------------------------------------------- #


@pytest.fixture
def embarcar(session, aeronave, operacao):
    """Etapa de 90 min na operação com (tripulante, função, posição)."""

    async def _embarcar(dia, a_bordo):
        missao = await _missao(session, '11gt')
        etapa = await _etapa(session, missao.id, date(2025, 6, dia))
        session.add(OperacaoEtapa(operacao_id=operacao.id, etapa_id=etapa.id))
        for trip, func, *bordo in a_bordo:
            session.add(
                TripEtapa(
                    etapa_id=etapa.id,
                    func=func,
                    func_bordo=bordo[0] if bordo else '1P',
                    trip_id=trip.id,
                )
            )
        await session.flush()

    return _embarcar


async def _tripulante(session, p_g, nome, func='pil'):
    user = UserFactory(p_g=p_g, nome_guerra=nome)
    session.add(user)
    await session.flush()
    trip = TripFactory(user_id=user.id, func=func, oper='in')
    session.add(trip)
    await session.flush()
    return trip


async def _sebo(client, operacao, token, campo='sebo'):
    resp = await client.get(
        f'/ops/operacoes/{operacao.id}', headers=_auth(token)
    )
    assert resp.status_code == HTTPStatus.OK
    return resp.json()['data'][campo]


async def test_sebo_ordem_e_dados_do_tripulante(
    client, session, operacao, embarcar, token
):
    """Mais horas primeiro; no empate, quem voou há mais tempo na operação
    e, no mesmo dia, o mais antigo."""
    # Criados fora da ordem esperada, para o id não a produzir por acaso.
    moderno = await _tripulante(session, '3s', 'moderno')
    antigo = await _tripulante(session, 'mj', 'antigo')
    parou = await _tripulante(session, '3s', 'parou')
    lider = await _tripulante(session, '3s', 'lider')

    # Os três empatam em duas etapas. `parou` começou depois dos outros, mas
    # o último voo dele é anterior.
    await embarcar(1, [(moderno, 'pil'), (antigo, 'pil'), (lider, 'pil')])
    await embarcar(2, [(parou, 'pil'), (lider, 'pil')])
    await embarcar(3, [(parou, 'pil')])
    await embarcar(5, [(moderno, 'pil'), (antigo, 'pil'), (lider, 'pil')])
    await session.commit()

    sebo = await _sebo(client, operacao, token)

    assert [s['nome_guerra'] for s in sebo] == [
        'lider',
        'parou',
        'antigo',
        'moderno',
    ]
    assert sebo[2] == {
        'trip_id': antigo.id,
        'nome': 'mj antigo',
        'p_g': 'mj',
        'nome_guerra': 'antigo',
        'oper': 'in',
        'func': 'pil',
        'etapas': 2,
        'horas': 180,
    }


async def test_sebo_soma_as_funcoes_e_mostra_a_predominante(
    client, session, operacao, embarcar, token
):
    """Duas funções: horas e etapas somam, o último voo é o de qualquer uma
    e aparece a função em que mais voou; no empate, a do cadastro."""
    duas = await _tripulante(session, 'mj', 'duas', func='mc')
    espelho = await _tripulante(session, '3s', 'espelho')
    so_uma = await _tripulante(session, '3s', 'uma')
    empate_mc = await _tripulante(session, '3s', 'empate mc', func='mc')
    empate_pil = await _tripulante(session, '3s', 'empate pil')

    empatados = [empate_mc, empate_pil]
    await embarcar(1, [(duas, 'pil'), (espelho, 'mc'), (so_uma, 'pil')])
    await embarcar(2, [(duas, 'pil'), (espelho, 'mc')])
    await embarcar(2, [(t, 'pil') for t in empatados])
    await embarcar(3, [(so_uma, 'pil'), *((t, 'mc') for t in empatados)])
    await embarcar(4, [(so_uma, 'pil')])
    await embarcar(6, [(duas, 'mc'), (espelho, 'pil')])
    await session.commit()

    sebo = await _sebo(client, operacao, token)

    # Os dois últimos voaram no dia 6, cada um numa função.
    assert [s['nome_guerra'] for s in sebo[:3]] == ['uma', 'duas', 'espelho']
    assert {
        s['nome_guerra']: (s['func'], s['etapas'], s['horas']) for s in sebo
    } == {
        'uma': ('pil', 3, 270),
        'duas': ('pil', 3, 270),
        'espelho': ('mc', 3, 270),
        'empate mc': ('mc', 2, 180),
        'empate pil': ('pil', 2, 180),
    }


async def test_sebo_por_funcao_separa_horas_e_posicoes(
    client, session, operacao, embarcar, token
):
    """Cada função só conta o voado nela: quem voou em duas aparece nas duas,
    e a ordem de uma não depende da outra."""
    piloto = await _tripulante(session, 'mj', 'piloto')
    outro = await _tripulante(session, 'cp', 'outro')
    await embarcar(1, [(piloto, 'pil', '1P'), (outro, 'pil', '2P')])
    await embarcar(2, [(outro, 'pil', '1P')])
    await embarcar(3, [(outro, 'pil', '1P'), (piloto, 'oe', 'O3')])
    await embarcar(4, [(piloto, 'oe', 'O3')])
    await embarcar(5, [(piloto, 'oe', 'I3')])
    await session.commit()

    funcoes = await _sebo(client, operacao, token, 'sebo_funcoes')

    assert {m['oper'] for f in funcoes for m in f['militares']} == {'in'}

    assert {
        f['func']: [
            (m['nome_guerra'], m['etapas'], m['horas'], m['posicoes'])
            for m in f['militares']
        ]
        for f in funcoes
    } == {
        'oe': [('piloto', 3, 270, {'O3': 180, 'I3': 90})],
        'pil': [
            ('outro', 3, 270, {'1P': 180, '2P': 90}),
            ('piloto', 1, 90, {'1P': 90}),
        ],
    }
    pilotos = funcoes[1]['militares']
    assert pilotos[1]['antiguidade'] < pilotos[0]['antiguidade']


async def test_sebo_predominante_soma_as_posicoes(
    client, session, operacao, embarcar, token
):
    """Três etapas de piloto, em posições diferentes, vencem duas de OE."""
    trip = await _tripulante(session, 'cp', 'piloto', func='oe')
    await embarcar(1, [(trip, 'pil', '1P')])
    await embarcar(2, [(trip, 'pil', '2P')])
    await embarcar(3, [(trip, 'pil', 'IN')])
    await embarcar(4, [(trip, 'oe', 'O3')])
    await embarcar(5, [(trip, 'oe', 'O3')])
    await session.commit()

    (linha,) = await _sebo(client, operacao, token)

    assert (linha['func'], linha['etapas']) == ('pil', 5)


async def test_sebo_so_conta_as_etapas_da_operacao(
    client, session, operacao, embarcar, token
):
    """Voo fora da operação, da própria org ou de outra, não entra."""
    dentro = await _tripulante(session, 'cp', 'dentro')
    fora = await _tripulante(session, 'mj', 'fora')
    await embarcar(1, [(dentro, 'pil')])
    for uae, trip in (('11gt', dentro), ('1gt', fora)):
        missao = await _missao(session, uae)
        etapa = await _etapa(session, missao.id, date(2025, 6, 2))
        session.add(
            TripEtapa(
                etapa_id=etapa.id,
                func='pil',
                func_bordo='1P',
                trip_id=trip.id,
            )
        )
    await session.commit()

    sebo = await _sebo(client, operacao, token)
    assert [(s['nome_guerra'], s['horas']) for s in sebo] == [('dentro', 90)]
    (pil,) = await _sebo(client, operacao, token, 'sebo_funcoes')
    assert [(m['nome_guerra'], m['horas']) for m in pil['militares']] == [
        ('dentro', 90)
    ]
