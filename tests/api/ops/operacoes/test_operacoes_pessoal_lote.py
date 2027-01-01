"""Efetivo em lote: quem voou e não está (`/pessoal/faltantes`) e a
associação de vários militares (`/pessoal/lote`).
"""

import json
from datetime import date, time
from http import HTTPStatus

import pytest
from sqlalchemy import select

from fcontrol_api.models.estatistica.etapa import Etapa, Missao, TripEtapa
from fcontrol_api.models.security.logs import UserActionLog
from fcontrol_api.models.shared.aeronaves import Aeronave
from fcontrol_api.models.shared.operacao import (
    OperacaoEtapa,
    OperacaoPessoal,
)
from tests.factories import OperacaoFactory, TripFactory, UserFactory

pytestmark = pytest.mark.anyio


def _auth(token):
    return {'Authorization': f'Bearer {token}'}


def _faltantes(op):
    return f'/ops/operacoes/{op.id}/pessoal/faltantes'


def _lote(op):
    return f'/ops/operacoes/{op.id}/pessoal/lote'


def _corpo(ids, **over):
    return {
        'user_ids': ids,
        'func': 'Tripulante',
        'sit': 'd',
        'data_ingresso': '2025-06-02',
        'data_regresso': '2025-06-08',
        **over,
    }


@pytest.fixture
async def operacao(session, users):
    user, _ = users
    op = OperacaoFactory(created_by=user.id)
    session.add(op)
    session.add(Aeronave(matricula='2850', active=True, sit='DI', obs=None))
    await session.commit()
    return op


@pytest.fixture
async def militar(session):
    async def _militar(p_g, nome, **over):
        user = UserFactory(p_g=p_g, nome_guerra=nome)
        session.add(user)
        await session.flush()
        for campo, valor in over.items():
            setattr(user, campo, valor)
        await session.commit()
        return user

    return _militar


@pytest.fixture
async def tripulante(session):
    async def _tripulante(user, **over):
        trip = TripFactory(user_id=user.id, func='pil', **over)
        session.add(trip)
        await session.commit()
        return trip

    return _tripulante


@pytest.fixture
async def voar(session, operacao):
    async def _voar(dia, *trips, op=operacao):
        missao = Missao(titulo=None, obs=None, uae='11gt')
        session.add(missao)
        await session.flush()
        etapa = Etapa(
            missao_id=missao.id,
            obs=None,
            data=date(2025, 6, dia),
            origem='SBGL',
            destino='SBBR',
            dep=time(10),
            arr=time(11),
            anv='2850',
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
        if op:
            session.add(OperacaoEtapa(operacao_id=op.id, etapa_id=etapa.id))
        for trip in trips:
            session.add(
                TripEtapa(
                    etapa_id=etapa.id,
                    func='pil',
                    func_bordo='1P',
                    trip_id=trip.id,
                )
            )
        await session.commit()

    return _voar


async def _gravados(session, op):
    return (
        await session.scalars(
            select(OperacaoPessoal.user_id).where(
                OperacaoPessoal.operacao_id == op.id
            )
        )
    ).all()


# --------------------------------------------------------------------------- #
# Faltantes
# --------------------------------------------------------------------------- #


async def test_faltantes_um_por_militar_por_antiguidade(
    client, session, militar, tripulante, voar, operacao, token
):
    # Criados fora da ordem esperada, para o id não a produzir por acaso.
    moderno = await militar('3s', 'moderno')
    antigo = await militar('cp', 'antigo')
    inativo = await militar('2s', 'inativo', active=False)
    de_fora = await militar('cp', 'fora', unidade='1gt')
    lotado = await militar('cp', 'lotado')
    so_no_solo = await militar('cp', 'solo')
    t_moderno = await tripulante(moderno)
    # Dois cadastros de tripulante do mesmo militar: um item só.
    t_antigo = await tripulante(antigo)
    t_antigo_2 = await tripulante(antigo, uae='1gt')
    t_inativo = await tripulante(inativo, active=False)
    t_fora = await tripulante(de_fora)
    t_lotado = await tripulante(lotado)
    t_solo = await tripulante(so_no_solo)
    await voar(5, t_antigo, t_moderno, t_inativo, t_fora, t_lotado)
    await voar(3, t_antigo_2)
    await voar(9, t_antigo)
    # Etapa fora da operação não conta, nem para as datas.
    await voar(1, t_solo, t_antigo, op=None)
    session.add(
        OperacaoPessoal(
            operacao_id=operacao.id,
            user_id=lotado.id,
            func='Apoio',
            sit='d',
            # Qualquer período tira da lista, cruze ou não o voo.
            data_ingresso=date(2025, 6, 10),
            data_regresso=date(2025, 6, 10),
        )
    )
    await session.commit()

    resp = await client.get(_faltantes(operacao), headers=_auth(token))

    assert resp.status_code == HTTPStatus.OK
    dados = resp.json()['data']
    assert [d['user_id'] for d in dados] == [
        antigo.id,
        inativo.id,
        moderno.id,
    ]
    assert dados[0] == {
        'user_id': antigo.id,
        'p_g': 'cp',
        'nome_guerra': 'antigo',
        'primeiro_voo': '2025-06-03',
        'ultimo_voo': '2025-06-09',
    }


async def test_faltantes_so_da_operacao_pedida(
    client, session, users, militar, tripulante, voar, operacao, token
):
    user, _ = users
    outra = OperacaoFactory(created_by=user.id)
    session.add(outra)
    await session.commit()
    daqui = await militar('cp', 'daqui')
    de_la = await militar('cp', 'dela')
    await voar(3, await tripulante(daqui))
    await voar(4, await tripulante(de_la), op=outra)
    # Estar no efetivo de outra operação não tira da lista desta.
    session.add(
        OperacaoPessoal(
            operacao_id=outra.id,
            user_id=daqui.id,
            func='Apoio',
            sit='d',
            data_ingresso=date(2025, 6, 3),
            data_regresso=date(2025, 6, 4),
        )
    )
    await session.commit()

    resp = await client.get(_faltantes(operacao), headers=_auth(token))

    assert [d['user_id'] for d in resp.json()['data']] == [daqui.id]


async def test_faltantes_outra_org_404(client, session, users, token):
    _, outro = users
    op = OperacaoFactory(created_by=outro.id, uae='1gt')
    session.add(op)
    await session.commit()

    resp = await client.get(_faltantes(op), headers=_auth(token))

    assert resp.status_code == HTTPStatus.NOT_FOUND


@pytest.mark.parametrize(
    ('acao', 'status'),
    [('view', HTTPStatus.FORBIDDEN), ('create', HTTPStatus.OK)],
)
async def test_faltantes_exige_create(
    client, operacao, make_perm_token, acao, status
):
    tok = await make_perm_token([('ops.operacoes.militar', acao)])

    resp = await client.get(_faltantes(operacao), headers=_auth(tok))

    assert resp.status_code == status


# --------------------------------------------------------------------------- #
# Lote
# --------------------------------------------------------------------------- #


async def test_lote_grava_todos_com_um_log(
    client, session, militar, operacao, token
):
    a = await militar('cp', 'ana')
    b = await militar('3s', 'bia', active=False)

    resp = await client.post(
        _lote(operacao), json=_corpo([a.id, b.id]), headers=_auth(token)
    )

    assert resp.status_code == HTTPStatus.CREATED
    assert resp.json()['data'] == {'adicionados': 2}
    assert sorted(await _gravados(session, operacao)) == sorted([a.id, b.id])
    logs = (
        await session.scalars(
            select(UserActionLog).where(
                UserActionLog.resource == 'ops.operacoes',
                UserActionLog.resource_id == operacao.id,
            )
        )
    ).all()
    assert [json.loads(log.after) for log in logs] == [
        {'pessoal_add': [a.id, b.id]}
    ]


@pytest.mark.parametrize('invalido', ['outra_unidade', 'inexistente'])
async def test_lote_militar_invalido_nao_grava_nada(
    client, session, militar, operacao, token, invalido
):
    bom = await militar('cp', 'ana')
    ruim = 999999
    if invalido == 'outra_unidade':
        ruim = (await militar('cp', 'fora', unidade='1gt')).id

    resp = await client.post(
        _lote(operacao), json=_corpo([bom.id, ruim]), headers=_auth(token)
    )

    assert resp.status_code == HTTPStatus.BAD_REQUEST
    assert resp.json()['message'] == 'Usuário inválido'
    assert await _gravados(session, operacao) == []


async def test_lote_periodo_cruzado_diz_quem_e_nao_grava_nada(
    client, session, militar, operacao, token
):
    livre = await militar('cp', 'ana')
    ocupado = await militar('3s', 'rômulo')
    session.add(
        OperacaoPessoal(
            operacao_id=operacao.id,
            user_id=ocupado.id,
            func='Apoio',
            sit='d',
            data_ingresso=date(2025, 6, 8),
            data_regresso=date(2025, 6, 9),
        )
    )
    await session.commit()

    resp = await client.post(
        _lote(operacao),
        json=_corpo([livre.id, ocupado.id]),
        headers=_auth(token),
    )

    assert resp.status_code == HTTPStatus.CONFLICT
    assert resp.json()['message'] == (
        '3S Rômulo já tem um período nesta operação entre '
        '08/06/2025 e 09/06/2025'
    )
    assert await _gravados(session, operacao) == [ocupado.id]


async def test_lote_periodo_que_nao_cruza_entra(
    client, session, militar, operacao, token
):
    a = await militar('cp', 'ana')
    url = _lote(operacao)
    await client.post(url, json=_corpo([a.id]), headers=_auth(token))

    resp = await client.post(
        url,
        json=_corpo(
            [a.id],
            data_ingresso='2025-06-09',
            data_regresso='2025-06-10',
        ),
        headers=_auth(token),
    )

    assert resp.status_code == HTTPStatus.CREATED
    assert await _gravados(session, operacao) == [a.id, a.id]


@pytest.mark.parametrize(
    'over',
    [
        {'user_ids': []},
        {'user_ids': [1, 1]},
        {'user_ids': list(range(1, 202))},
        {'data_regresso': '2025-06-01'},
        {'func': 'Outra'},
    ],
    ids=['vazio', 'repetido', 'mais_de_200', 'periodo', 'funcao'],
)
async def test_lote_corpo_invalido_422(client, session, operacao, token, over):
    resp = await client.post(
        _lote(operacao),
        json=_corpo([1]) | over,
        headers=_auth(token),
    )

    assert resp.status_code == HTTPStatus.UNPROCESSABLE_ENTITY
    assert await _gravados(session, operacao) == []


async def test_lote_outra_org_404(client, session, users, token):
    user, outro = users
    op = OperacaoFactory(created_by=outro.id, uae='1gt')
    session.add(op)
    await session.commit()

    resp = await client.post(
        _lote(op), json=_corpo([user.id]), headers=_auth(token)
    )

    assert resp.status_code == HTTPStatus.NOT_FOUND
    assert await _gravados(session, op) == []


async def test_lote_exige_create(
    client, session, militar, operacao, make_perm_token
):
    a = await militar('cp', 'ana')
    tok = await make_perm_token([
        ('ops.operacoes.militar', 'view'),
        ('ops.operacoes.militar', 'update'),
    ])

    resp = await client.post(
        _lote(operacao), json=_corpo([a.id]), headers=_auth(tok)
    )

    assert resp.status_code == HTTPStatus.FORBIDDEN
    assert await _gravados(session, operacao) == []
