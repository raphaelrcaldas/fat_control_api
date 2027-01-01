"""REDOP: o voado na operação até a referência, no dia e acumulado."""

from datetime import date, time
from decimal import Decimal
from http import HTTPStatus

import pytest

from fcontrol_api.models.estatistica.etapa import (
    Etapa,
    HeavyCDS,
    Missao,
    PqdEtapa,
    REVOEtapa,
)
from fcontrol_api.models.shared.aeronaves import Aeronave
from fcontrol_api.models.shared.operacao import OperacaoEtapa
from tests.factories import OperacaoFactory

pytestmark = pytest.mark.anyio


def _auth(token):
    return {'Authorization': f'Bearer {token}'}


@pytest.fixture
async def operacao(session, users):
    user, _ = users
    op = OperacaoFactory(
        created_by=user.id,
        data_inicio=date(2025, 6, 1),
        data_fim=date(2025, 6, 10),
    )
    session.add(op)
    for matricula in ('2850', '2851'):
        session.add(
            Aeronave(matricula=matricula, active=True, sit='DI', obs=None)
        )
    await session.commit()
    return op


@pytest.fixture
async def voar(session, operacao):
    """Etapa da operação: dia, origem, destino, dep e arr."""
    missao = Missao(titulo=None, obs=None, uae='11gt')
    session.add(missao)
    await session.flush()

    async def _voar(
        dia,
        origem,
        destino,
        dep,
        arr,
        *,
        anv='2850',
        outra_missao=False,
        na_operacao=True,
        **dados,
    ):
        if 'lub' in dados:
            dados['lub'] = Decimal(str(dados['lub']))
        da_etapa = missao
        if outra_missao:
            da_etapa = Missao(titulo=None, obs=None, uae='11gt')
            session.add(da_etapa)
            await session.flush()
        etapa = Etapa(
            missao_id=da_etapa.id,
            obs=None,
            data=date(2025, 6, dia),
            origem=origem,
            destino=destino,
            dep=time.fromisoformat(dep),
            arr=time.fromisoformat(arr),
            anv=anv,
            pousos=1,
            tow=None,
            nivel=None,
            sagem=False,
            parte1=False,
            **{'pax': None, 'carga': None, 'comb': None, 'lub': None, **dados},
        )
        session.add(etapa)
        await session.flush()
        if na_operacao:
            session.add(
                OperacaoEtapa(operacao_id=operacao.id, etapa_id=etapa.id)
            )
        await session.commit()
        return etapa

    return _voar


@pytest.fixture
def redop(client, operacao, token):
    async def _redop(dia, hora='00:00'):
        resp = await client.get(
            f'/ops/operacoes/{operacao.id}/redop',
            params={'data': f'2025-06-{dia:02}', 'hora': hora},
            headers=_auth(token),
        )
        assert resp.status_code == HTTPStatus.OK
        return resp.json()['data']

    return _redop


async def test_acumulado_e_as_24_horas_ate_a_referencia(voar, redop):
    await voar(1, 'SBGL', 'SBBR', '10:00', '11:30', comb=3000, lub=0.1, pax=5)
    # Pousa exatamente 24h antes: já entrou no relatório anterior.
    await voar(2, 'SBBR', 'SBGL', '11:00', '12:00', comb=1000, lub=0.2)
    await voar(2, 'SBGL', 'SBBR', '13:00', '14:00', comb=2000, carga=400)
    # Pousa na hora da referência: conta.
    await voar(3, 'SBBR', 'SBGL', '10:00', '12:00', comb=4000, lub=0.3)
    await voar(3, 'SBGL', 'SBBR', '12:00', '13:00', comb=9000)

    r = await redop(3, '12:00')

    assert r['referencia'] == '2025-06-03T12:00:00'
    assert r['inicio_dia'] == '2025-06-02T12:00:00'
    zeros = {
        'pqd': 0,
        'cargas_lancadas': 0,
        'peso_lancado': 0,
        'comb_transf': 0,
        'sem_comb': 0,
    }
    assert r['dia'] == {
        'horas': 180,
        'voos': 2,
        'etapas': 2,
        'pax': 0,
        'carga': 400,
        'comb': 6000,
        'lub': 0.3,
        **zeros,
    }
    assert r['acumulado'] == {
        'horas': 330,
        'voos': 4,
        'etapas': 4,
        'pax': 5,
        'carga': 400,
        'comb': 10000,
        'lub': 0.6,
        **zeros,
    }
    # Decolou na própria referência: nem conta, nem está em andamento.
    assert r['em_andamento'] == []


async def test_trechos_em_rota_sao_um_voo_so(voar, redop):
    """O voo que cruza 00:00Z entra inteiro no dia em que pousa. O outro
    avião, em ROTA à mesma hora, não se mistura."""
    primeira = await voar(
        1, 'SBGL', 'ROTA', '23:00', '23:30', comb=5000, lub=0.2
    )
    await voar(1, 'ROTA', 'ROTA', '23:30', '00:00')
    await voar(2, 'ROTA', 'SBBR', '00:00', '01:00', comb=500, lub=0.3)
    await voar(1, 'SBGL', 'ROTA', '22:00', '00:00', anv='2851')
    await voar(2, 'ROTA', 'SBRF', '00:00', '03:00', anv='2851')

    antes = await redop(2)
    assert antes['acumulado']['voos'] == 0
    assert antes['acumulado']['comb'] == 0
    assert [v['destino'] for v in antes['em_andamento']] == ['SBRF', 'SBBR']
    assert antes['incompletos'] == []

    depois = await redop(3)
    assert depois['dia'] == depois['acumulado']
    assert depois['dia']['voos'] == 2
    assert depois['dia']['etapas'] == 5
    assert depois['dia']['sem_comb'] == 1
    assert depois['voos_dia'][1] == {
        'id': primeira.id,
        'anv': '2850',
        'origem': 'SBGL',
        'destino': 'SBBR',
        'inicio': '2025-06-01T23:00:00',
        'fim': '2025-06-02T01:00:00',
        'etapas': 3,
        'tvoo': 120,
        'comb': 5500,
        'lub': 0.5,
    }


async def test_trecho_sem_par_fica_fora_e_e_avisado(voar, redop):
    await voar(1, 'SBGL', 'ROTA', '10:00', '11:00', comb=1000)
    # Começa dez minutos depois: não é a continuação.
    await voar(1, 'ROTA', 'SBBR', '11:10', '12:00', comb=1000)
    await voar(5, 'SBGL', 'ROTA', '10:00', '11:00')

    r = await redop(2)

    assert r['acumulado']['voos'] == 0
    assert r['acumulado']['comb'] == 0
    assert [(v['origem'], v['destino']) for v in r['incompletos']] == [
        ('SBGL', 'ROTA'),
        ('ROTA', 'SBBR'),
    ]


async def test_trechos_de_missoes_diferentes_nao_se_emendam(voar, redop):
    await voar(1, 'SBGL', 'ROTA', '10:00', '11:00')
    await voar(1, 'ROTA', 'SBBR', '11:00', '12:00', outra_missao=True)

    r = await redop(2)

    assert r['acumulado']['voos'] == 0
    assert len(r['incompletos']) == 2


async def test_etapa_fora_da_operacao_nao_entra(session, users, voar, redop):
    """Nem a solta nem a que é de outra operação."""
    await voar(1, 'SBGL', 'SBBR', '10:00', '11:00')
    await voar(1, 'SBBR', 'SBGL', '12:00', '13:00', na_operacao=False)
    alheia = await voar(1, 'SBGL', 'SBRF', '14:00', '15:00', na_operacao=False)
    outra = OperacaoFactory(created_by=users[0].id, uae='1gt')
    session.add(outra)
    await session.flush()
    session.add(OperacaoEtapa(operacao_id=outra.id, etapa_id=alheia.id))
    await session.commit()

    r = await redop(2)

    assert (r['acumulado']['voos'], r['acumulado']['horas']) == (1, 60)
    assert len(r['voos_dia']) == 1


async def test_lancamentos_e_revo(session, voar, redop):
    """Somas das tabelas filhas, sem multiplicar entre elas; carga com peso
    zero não conta."""
    etapa = await voar(1, 'SBGL', 'SBGL', '10:00', '11:00', comb=1000)
    session.add_all([
        PqdEtapa(etapa_id=etapa.id, tipo='LIVRE', qtd=10),
        PqdEtapa(etapa_id=etapa.id, tipo='VTC', qtd=20),
        REVOEtapa(etapa_id=etapa.id, comb_transf=700),
        HeavyCDS(etapa_id=etapa.id, tipo='cds', peso=300, dist=0, radial=0),
        HeavyCDS(etapa_id=etapa.id, tipo='heavy', peso=900, dist=0, radial=0),
        HeavyCDS(etapa_id=etapa.id, tipo='heavy', peso=0, dist=0, radial=0),
    ])
    await session.commit()

    dia = (await redop(2))['dia']

    assert dia['comb'] == 1000
    assert dia['pqd'] == 30
    assert dia['comb_transf'] == 700
    assert dia['cargas_lancadas'] == 2
    assert dia['peso_lancado'] == 1200


async def test_operacao_de_outra_org_404(client, session, users, token):
    user, _ = users
    op = OperacaoFactory(created_by=user.id, uae='1gt')
    session.add(op)
    await session.commit()
    resp = await client.get(
        f'/ops/operacoes/{op.id}/redop',
        params={'data': '2025-06-02'},
        headers=_auth(token),
    )
    assert resp.status_code == HTTPStatus.NOT_FOUND


async def test_sem_permissao_403(client, operacao, token_sem_perm):
    resp = await client.get(
        f'/ops/operacoes/{operacao.id}/redop',
        params={'data': '2025-06-02'},
        headers=_auth(token_sem_perm),
    )
    assert resp.status_code == HTTPStatus.FORBIDDEN


async def test_hora_com_fuso_422(client, operacao, token):
    resp = await client.get(
        f'/ops/operacoes/{operacao.id}/redop',
        params={'data': '2025-06-01', 'hora': '10:00-03:00'},
        headers=_auth(token),
    )
    assert resp.status_code == HTTPStatus.UNPROCESSABLE_ENTITY
