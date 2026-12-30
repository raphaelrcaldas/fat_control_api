"""Relatorio individual: funcao da etapa, deduplicacao e dono-ou-permissao."""

from datetime import UTC, date, datetime, time
from http import HTTPStatus
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from fcontrol_api.models.estatistica.esf_aer import EsforcoAereo
from fcontrol_api.models.estatistica.etapa import (
    Etapa,
    Missao,
    OIEtapa,
    TipoMissao,
    TripEtapa,
)
from fcontrol_api.models.estatistica.horas_anteriores import (
    HorasAntCadastro,
    HorasAntLinha,
)
from fcontrol_api.models.security.resources import (
    Permissions,
    Resources,
    RolePermissions,
    Roles,
    UserRole,
)
from fcontrol_api.models.shared.aeronaves import Aeronave
from fcontrol_api.models.shared.funcoes import FuncaoUae
from fcontrol_api.routers.estatistica import relatorio_anual
from fcontrol_api.services.horas_voo import SaldoAno
from fcontrol_api.services.relatorio_anual import apurar_por_projeto
from tests.api.fatbird.conftest import auth
from tests.factories import TripFactory, UserFactory

pytestmark = pytest.mark.anyio
ANO = 2025
MOTIVO = 'Ano anterior à data de cadastro das horas'
# Chaves que identificariam missão ou etapa de outra organização.
CHAVES_DE_ETAPA = {'id', 'missao_id', 'etapa_id', 'missao', 'data', 'anv'}


def url(trip_id):
    return f'/estatistica/tripulantes/{trip_id}/relatorio-anual'


@pytest.fixture
async def refs(session):
    esf = EsforcoAereo(
        tipo='AVIAO',
        modelo='KC-390',
        grupo='COMPREP',
        prog='PRPO',
        sub_prog=None,
        aplicacao=None,
    )
    tipo = TipoMissao(cod='ADT', desc='Adestramento')
    session.add_all([
        esf,
        tipo,
        Aeronave(matricula='2870', active=True, sit='DI', obs=None),
        Aeronave(
            matricula='9970',
            active=True,
            sit='DI',
            obs=None,
            projeto='S8',
        ),
        Aeronave(
            matricula='2470',
            active=True,
            sit='DI',
            obs=None,
            projeto='C1',
        ),
    ])
    await session.flush()
    return esf.id, tipo.id


async def etapa(
    session,
    refs,
    trip_id,
    *,
    funcoes=('lm',),
    ano=ANO,
    sim=False,
    org='11gt',
    regimes=(),
    data=None,
    anv=None,
    bordo='AC',
    pousos=None,
):
    missao = Missao(
        titulo='104',
        obs=None,
        uae=org,
        is_simulador=sim,
    )
    session.add(missao)
    await session.flush()
    voo = Etapa(
        missao_id=missao.id,
        obs=None,
        data=data or date(ano, 3, 10),
        origem='SBGL',
        destino='SBBR',
        dep=time(10),
        arr=time(12),
        anv=anv or ('9970' if sim else '2870'),
        pousos=(0 if sim else 2) if pousos is None else pousos,
        tow=None,
        pax=None,
        carga=None,
        comb=None,
        lub=None,
        nivel=None,
        sagem=True,
        parte1=True,
    )
    session.add(voo)
    await session.flush()
    for func in funcoes:
        session.add(
            TripEtapa(
                etapa_id=voo.id,
                trip_id=trip_id,
                func=func,
                func_bordo=bordo,
            )
        )
    esf_id, tipo_id = refs
    for reg, minutos in regimes:
        session.add(
            OIEtapa(
                etapa_id=voo.id,
                esf_aer_id=esf_id,
                tvoo=minutos,
                reg=reg,
                tipo_missao_id=tipo_id,
            )
        )
    await session.flush()
    return voo.id


async def cadastrar(session, user_id, data_cadastro, *linhas):
    """Cadastro de horas anteriores: `(projeto, total, ano, ultimo_voo)`."""
    session.add(HorasAntCadastro(user_id=user_id, data_cadastro=data_cadastro))
    await session.flush()
    session.add_all([
        HorasAntLinha(
            user_id=user_id,
            projeto=projeto,
            min_total=total,
            min_ano=no_ano,
            ultimo_voo=ultimo,
        )
        for projeto, total, no_ano, ultimo in linhas
    ])
    await session.flush()


@pytest.fixture
def congelar(monkeypatch):
    """Congela o relógio da rota: `congelar(datetime(..., tzinfo=UTC))`."""

    def _congelar(instante):
        class RelogioParado(datetime):
            @classmethod
            def now(cls, tz=None):
                return instante.astimezone(tz)

        monkeypatch.setattr(relatorio_anual, 'datetime', RelogioParado)

    return _congelar


@pytest.fixture
async def vinculo_1gt(session, trip_user):
    """A mesma pessoa do `trip_user`, também tripulante na '1gt'."""
    user, _ = trip_user
    trip = TripFactory(user_id=user.id, uae='1gt', proj='c-130')
    session.add(trip)
    await session.flush()
    return trip.id


def chaves(no):
    """Todas as chaves de um JSON aninhado."""
    if isinstance(no, dict):
        return set(no) | {c for v in no.values() for c in chaves(v)}
    if isinstance(no, list):
        return {c for v in no for c in chaves(v)}
    return set()


def sem_identificador_de_etapa(data):
    resto = {k: v for k, v in data.items() if k != 'tripulante'}
    return not (chaves(resto) & CHAVES_DE_ETAPA)


async def test_funcoes_da_etapa_independem_do_cadastro(
    client,
    session,
    trip_user,
    trip_token,
    refs,
):
    _, trip = trip_user
    trip.func = 'pil'
    await etapa(session, refs, trip.id, funcoes=('lm',))
    await etapa(session, refs, trip.id, funcoes=('ml',))
    await etapa(session, refs, trip.id, funcoes=('ml',), ano=ANO - 1)
    await session.commit()

    resp = await client.get(
        url(trip.id), params={'ano': ANO}, headers=auth(trip_token)
    )
    assert resp.status_code == HTTPStatus.OK
    data = resp.json()['data']
    assert data['ano'] == ANO
    assert 'func' not in data['tripulante']
    assert data['tripulante']['id'] == trip.id
    real = data['aeronaves']
    assert real['total']['tvoo'] == 240
    assert real['total']['etapas'] == 2
    assert {r['func']: r['tvoo'] for r in real['por_funcao']} == {
        'lm': 120,
        'ml': 120,
    }
    assert {r['func'] for r in real['por_aeronave_funcao']} == {'lm', 'ml'}
    assert {r['modelo'] for r in real['por_aeronave_funcao']} == {'kc-390'}


async def test_multiplas_ois_e_funcoes_nao_multiplicam_total(
    client,
    session,
    trip_user,
    trip_token,
    refs,
):
    _, trip = trip_user
    await etapa(
        session,
        refs,
        trip.id,
        funcoes=('lm', 'lm', 'ml'),
        bordo='1P',
        regimes=(('d', 60), ('n', 30), ('v', 30)),
    )
    await session.commit()
    resp = await client.get(
        url(trip.id), params={'ano': ANO}, headers=auth(trip_token)
    )
    assert resp.status_code == HTTPStatus.OK
    real = resp.json()['data']['aeronaves']
    assert real['total'] == {
        'tvoo': 120,
        'diurno': 60,
        'noturno': 60,
        'nvg': 30,
        'sem_regime': 0,
        'pousos': 2,
        'etapas': 1,
        'ultimo_voo': '2025-03-10',
    }
    assert {r['func']: r['tvoo'] for r in real['por_funcao']} == {
        'lm': 120,
        'ml': 120,
    }
    for row in real['por_funcao'] + real['por_aeronave_funcao']:
        assert row['noturno'] == 60
        assert row['nvg'] == 30
        assert row['sem_regime'] == 0


@pytest.mark.parametrize('sim', [False, True])
async def test_nvg_compoe_noturno_e_nao_o_tempo_sem_regime(
    client, session, trip_user, trip_token, refs, sim
):
    _, trip = trip_user
    await etapa(session, refs, trip.id, sim=sim, regimes=(('v', 120),))
    await session.commit()
    response = await client.get(
        url(trip.id), params={'ano': ANO}, headers=auth(trip_token)
    )
    assert response.status_code == HTTPStatus.OK
    resumo = response.json()['data']['simuladores' if sim else 'aeronaves']
    for row in [
        resumo['total'],
        *resumo['por_funcao'],
        *resumo['por_aeronave_funcao'],
    ]:
        assert row['tvoo'] == 120
        assert row['diurno'] == 0
        assert row['noturno'] == 120
        assert row['nvg'] == 120
        assert row['sem_regime'] == 0


async def test_tempo_sem_regime_desconta_o_nvg_uma_vez(
    client, session, trip_user, trip_token, refs
):
    _, trip = trip_user
    await etapa(
        session, refs, trip.id, regimes=(('d', 20), ('n', 30), ('v', 40))
    )
    await session.commit()
    response = await client.get(
        url(trip.id), params={'ano': ANO}, headers=auth(trip_token)
    )
    assert response.status_code == HTTPStatus.OK
    total = response.json()['data']['aeronaves']['total']
    assert total['tvoo'] == 120
    assert total['diurno'] == 20
    assert total['noturno'] == 70
    assert total['nvg'] == 40
    assert total['sem_regime'] == 30


@pytest.mark.parametrize('sim', [False, True])
async def test_regimes_acima_do_tvoo_nao_geram_sem_regime_negativo(
    client, session, trip_user, trip_token, refs, sim
):
    _, trip = trip_user
    # Dado legado: 100 + 50 de regimes numa etapa de 120. O excesso zera e
    # nao abate o sem_regime legitimo (30) da etapa seguinte.
    await etapa(
        session,
        refs,
        trip.id,
        sim=sim,
        regimes=(('d', 100), ('n', 50)),
    )
    await etapa(
        session,
        refs,
        trip.id,
        sim=sim,
        data=date(ANO, 3, 11),
        regimes=(('d', 90),),
    )
    await session.commit()
    response = await client.get(
        url(trip.id), params={'ano': ANO}, headers=auth(trip_token)
    )
    assert response.status_code == HTTPStatus.OK
    resumo = response.json()['data']['simuladores' if sim else 'aeronaves']
    for row in [
        resumo['total'],
        *resumo['por_funcao'],
        *resumo['por_aeronave_funcao'],
    ]:
        assert row['tvoo'] == 240
        assert row['diurno'] == 190
        assert row['noturno'] == 50
        assert row['sem_regime'] == 30


async def test_simulador_e_etapas_sem_regime(
    client,
    session,
    trip_user,
    trip_token,
    refs,
):
    _, trip = trip_user
    await etapa(session, refs, trip.id)
    await etapa(session, refs, trip.id, sim=True, regimes=(('d', 120),))
    await session.commit()
    resp = await client.get(
        url(trip.id), params={'ano': ANO}, headers=auth(trip_token)
    )
    assert resp.status_code == HTTPStatus.OK
    data = resp.json()['data']
    assert data['aeronaves']['total']['tvoo'] == 120
    assert data['aeronaves']['total']['sem_regime'] == 120
    assert data['aeronaves']['total']['diurno'] == 0
    assert data['simuladores']['total']['tvoo'] == 120
    assert data['simuladores']['total']['diurno'] == 120


async def test_ano_sem_voos_devolve_resumo_zerado(
    client,
    trip_user,
    trip_token,
):
    _, trip = trip_user
    resp = await client.get(
        url(trip.id), params={'ano': ANO}, headers=auth(trip_token)
    )
    assert resp.status_code == HTTPStatus.OK
    for bloco in ('aeronaves', 'simuladores'):
        data = resp.json()['data'][bloco]
        assert data['total']['tvoo'] == 0
        assert data['total']['ultimo_voo'] is None
        assert data['por_funcao'] == []
        assert data['por_aeronave_funcao'] == []


async def test_tripulante_nao_consulta_relatorio_de_colega(
    client,
    outro_trip,
    trip_token,
):
    _, trip = outro_trip
    resp = await client.get(
        url(trip.id), params={'ano': ANO}, headers=auth(trip_token)
    )
    assert resp.status_code == HTTPStatus.FORBIDDEN


async def test_admin_consulta_tripulante_da_propria_org(
    client,
    trip_user,
    token,
):
    _, trip = trip_user
    resp = await client.get(
        url(trip.id), params={'ano': ANO}, headers=auth(token)
    )
    assert resp.status_code == HTTPStatus.OK


async def test_admin_nao_consulta_tripulante_de_outra_org(
    client,
    session,
    token,
):
    user = UserFactory(unidade='1gt')
    session.add(user)
    await session.flush()
    trip = TripFactory(user_id=user.id, uae='1gt')
    session.add(trip)
    await session.commit()
    resp = await client.get(
        url(trip.id), params={'ano': ANO}, headers=auth(token)
    )
    assert resp.status_code == HTTPStatus.NOT_FOUND
    assert resp.json()['message'] == 'Tripulante não encontrado'


async def test_horas_de_missao_de_outra_org_somam_sem_expor_a_etapa(
    client,
    session,
    trip_user,
    trip_token,
    refs,
):
    """Mesmo vínculo, missão de outra organização: soma (decisão de
    2026-12-17, "Exposição confirmada"), só como agregado."""
    _, trip = trip_user
    await etapa(session, refs, trip.id)
    await etapa(session, refs, trip.id, org='1gt', data=date(ANO, 4, 1))
    await session.commit()
    resp = await client.get(
        url(trip.id), params={'ano': ANO}, headers=auth(trip_token)
    )
    assert resp.status_code == HTTPStatus.OK
    data = resp.json()['data']
    assert data['aeronaves']['total']['tvoo'] == 240
    assert data['aeronaves']['total']['etapas'] == 2
    assert data['aeronaves']['total']['ultimo_voo'] == f'{ANO}-04-01'
    assert [(p['projeto'], p['tvoo']) for p in data['por_projeto']] == [
        ('C8', 240)
    ]
    assert sem_identificador_de_etapa(data)


async def test_horas_de_outro_vinculo_em_outra_org_somam_sem_expor_a_etapa(
    client,
    session,
    trip_user,
    trip_token,
    refs,
    vinculo_1gt,
):
    _, trip = trip_user
    await etapa(session, refs, trip.id)
    await etapa(
        session,
        refs,
        vinculo_1gt,
        org='1gt',
        anv='2470',
        data=date(ANO, 4, 1),
        funcoes=('pil',),
    )
    await session.commit()
    resp = await client.get(
        url(trip.id), params={'ano': ANO}, headers=auth(trip_token)
    )
    assert resp.status_code == HTTPStatus.OK
    data = resp.json()['data']
    assert data['aeronaves']['total']['tvoo'] == 240
    assert {r['func']: r['tvoo'] for r in data['aeronaves']['por_funcao']} == {
        'lm': 120,
        'pil': 120,
    }
    assert [(p['projeto'], p['tvoo']) for p in data['por_projeto']] == [
        ('C1', 120),
        ('C8', 120),
    ]
    assert sem_identificador_de_etapa(data)


@pytest.mark.parametrize('ano', [2019, 10000])
async def test_ano_invalido(client, trip_user, trip_token, ano):
    _, trip = trip_user
    resp = await client.get(
        url(trip.id), params={'ano': ano}, headers=auth(trip_token)
    )
    assert resp.status_code == HTTPStatus.UNPROCESSABLE_ENTITY


async def test_sem_token(client, trip_user):
    _, trip = trip_user
    resp = await client.get(url(trip.id), params={'ano': ANO})
    assert resp.status_code == HTTPStatus.UNAUTHORIZED


@pytest.mark.parametrize(
    ('org', 'status'),
    [
        ('11gt', HTTPStatus.OK),
        ('1gt', HTTPStatus.FORBIDDEN),
    ],
)
async def test_permissao_de_leitura_so_vale_na_org_ativa(
    client,
    session,
    trip_user,
    trip_token,
    outro_trip,
    org,
    status,
):
    user, _ = trip_user
    _, alvo = outro_trip
    recurso = await session.scalar(
        select(Resources).where(Resources.name == 'ops.tripulantes')
    )
    if recurso is None:
        recurso = Resources(name='ops.tripulantes', description='Tripulantes')
        session.add(recurso)
        await session.flush()
    permissao = Permissions(
        resource_id=recurso.id,
        name='view',
        description='Leitura',
    )
    role = Roles(name='leitor_relatorio', description='Leitura de tripulantes')
    session.add_all([permissao, role])
    await session.flush()
    session.add_all([
        RolePermissions(role_id=role.id, permission_id=permissao.id),
        UserRole(user_id=user.id, role_id=role.id, organizacao_id=org),
    ])
    alvo_id = alvo.id
    await session.commit()
    # O Role recem-criado tem permissions=[] no identity map. Recarregar
    # reproduz a sessao de uma requisicao real, com os grants persistidos.
    session.expire_all()
    resp = await client.get(
        url(alvo_id), params={'ano': ANO}, headers=auth(trip_token)
    )
    assert resp.status_code == status


async def test_ano_omitido_usa_ano_corrente(
    client, trip_user, trip_token, congelar
):
    congelar(datetime(2026, 6, 15, 12, 0, tzinfo=UTC))
    _, trip = trip_user
    resp = await client.get(url(trip.id), headers=auth(trip_token))
    assert resp.status_code == HTTPStatus.OK
    assert resp.json()['data']['ano'] == 2026


async def test_etapa_futura_fica_fora_dos_totais_e_do_ultimo_voo(
    client, session, trip_user, trip_token, refs, congelar
):
    congelar(datetime(2026, 6, 15, 12, 0, tzinfo=UTC))
    passada = date(2026, 1, 1)
    _, trip = trip_user
    await etapa(session, refs, trip.id, data=passada)
    await etapa(session, refs, trip.id, data=date(2026, 6, 16))
    await session.commit()
    data = await relatorio(client, trip.id, trip_token, ano=2026)
    total = data['aeronaves']['total']
    assert total['tvoo'] == 120
    assert total['etapas'] == 1
    assert total['ultimo_voo'] == passada.isoformat()


async def test_cadastro_sem_nome_completo_nao_impede_relatorio(
    client,
    session,
    trip_user,
    trip_token,
):
    user, trip = trip_user
    user.nome_completo = None
    await session.commit()
    resp = await client.get(url(trip.id), headers=auth(trip_token))
    assert resp.status_code == HTTPStatus.OK
    assert resp.json()['data']['tripulante']['nome_completo'] is None


async def test_contexto_sistema_nao_le_relatorio(
    client,
    trip_user,
    token_sistema,
):
    _, trip = trip_user
    resp = await client.get(url(trip.id), headers=auth(token_sistema))
    assert resp.status_code == HTTPStatus.BAD_REQUEST


@pytest.mark.parametrize('trip_id', [0, 2_147_483_648])
async def test_id_fora_da_faixa(client, trip_token, trip_id):
    resp = await client.get(url(trip_id), headers=auth(trip_token))
    assert resp.status_code == HTTPStatus.UNPROCESSABLE_ENTITY


# ── Horas anteriores e totais por projeto no ano ────────────────


async def relatorio(client, trip_id, token, ano=ANO):
    resp = await client.get(
        url(trip_id), params={'ano': ano}, headers=auth(token)
    )
    assert resp.status_code == HTTPStatus.OK
    return resp.json()['data']


async def test_sem_cadastro_por_projeto_soma_regimes_por_projeto(
    client, session, trip_user, trip_token, refs
):
    _, trip = trip_user
    await etapa(session, refs, trip.id, regimes=(('d', 60), ('n', 30)))
    await etapa(
        session,
        refs,
        trip.id,
        data=date(ANO, 5, 2),
        regimes=(('v', 40),),
    )
    await etapa(session, refs, trip.id, sim=True, regimes=(('d', 120),))
    # Outro ano: fora.
    await etapa(session, refs, trip.id, ano=ANO - 1)
    await session.commit()

    data = await relatorio(client, trip.id, trip_token)
    assert data['data_cadastro'] is None
    assert data['por_projeto_motivo'] is None
    assert data['por_projeto'] == [
        {
            'projeto': 'C8',
            'modelo': 'kc-390',
            'is_sim': False,
            'tvoo': 240,
            'diurno': 60,
            'noturno': 70,
            'nvg': 40,
            'sem_regime': 110,
            'horas_cadastro': 0,
            'ultimo_voo': f'{ANO}-05-02',
        },
        {
            'projeto': 'S8',
            'modelo': 'sim kc-390',
            'is_sim': True,
            'tvoo': 120,
            'diurno': 120,
            'noturno': 0,
            'nvg': 0,
            'sem_regime': 0,
            'horas_cadastro': 0,
            'ultimo_voo': f'{ANO}-03-10',
        },
    ]


async def test_cadastro_no_ano_corta_etapas_e_soma_horas_no_ano(
    client, session, trip_user, trip_token, refs
):
    user, trip = trip_user
    await cadastrar(
        session,
        user.id,
        date(ANO, 7, 1),
        ('C8', 60000, 600, date(ANO, 6, 1)),
        # Sem horas no ano e sem etapa no ano: não aparece.
        ('C1', 9000, 0, date(ANO - 1, 3, 1)),
    )
    # Anterior à data de cadastro: absorvida no saldo, sai de tudo.
    await etapa(session, refs, trip.id, regimes=(('d', 120),))
    await etapa(
        session,
        refs,
        trip.id,
        data=date(ANO, 7, 1),
        regimes=(('d', 60),),
        bordo='1P',
    )
    await session.commit()

    data = await relatorio(client, trip.id, trip_token)
    assert data['data_cadastro'] == f'{ANO}-07-01'
    assert data['por_projeto_motivo'] is None
    total = data['aeronaves']['total']
    assert total == {
        'tvoo': 720,
        'diurno': 60,
        'noturno': 0,
        'nvg': 0,
        'sem_regime': 660,
        'pousos': 2,
        'etapas': 1,
        'ultimo_voo': f'{ANO}-07-01',
    }
    [lm] = data['aeronaves']['por_funcao']
    assert (lm['tvoo'], lm['sem_regime'], lm['etapas']) == (120, 60, 1)
    [lm_anv] = data['aeronaves']['por_aeronave_funcao']
    assert (lm_anv['tvoo'], lm_anv['sem_regime']) == (120, 60)
    assert data['simuladores']['total']['tvoo'] == 0
    [c8] = data['por_projeto']
    assert (c8['projeto'], c8['tvoo'], c8['diurno'], c8['sem_regime']) == (
        'C8',
        720,
        60,
        660,
    )
    assert c8['horas_cadastro'] == 600
    assert c8['ultimo_voo'] == f'{ANO}-07-01'


async def test_horas_cadastro_separa_a_origem_por_projeto(
    client, session, trip_user, trip_token, refs
):
    """`horas_cadastro` é a parcela do cadastro já contida em `tvoo` e
    `sem_regime`; projeto só com etapas fica zerado."""
    user, trip = trip_user
    await cadastrar(
        session,
        user.id,
        date(ANO, 7, 1),
        ('C8', 60000, 600, date(ANO, 6, 1)),
    )
    await etapa(
        session,
        refs,
        trip.id,
        data=date(ANO, 7, 2),
        regimes=(('d', 50),),
    )
    await etapa(session, refs, trip.id, data=date(ANO, 7, 3), anv='2470')
    await session.commit()

    data = await relatorio(client, trip.id, trip_token)
    assert {
        p['projeto']: (p['tvoo'], p['sem_regime'], p['horas_cadastro'])
        for p in data['por_projeto']
    } == {'C1': (120, 120, 0), 'C8': (720, 670, 600)}


async def test_horas_no_ano_de_simulador_vao_para_simuladores(
    client, session, trip_user, trip_token, refs
):
    user, trip = trip_user
    await cadastrar(
        session, user.id, date(ANO, 7, 1), ('S8', 3000, 300, date(ANO, 6, 1))
    )
    await session.commit()

    data = await relatorio(client, trip.id, trip_token)
    assert data['aeronaves']['total']['tvoo'] == 0
    sim = data['simuladores']['total']
    assert (sim['tvoo'], sim['sem_regime'], sim['etapas'], sim['pousos']) == (
        300,
        300,
        0,
        0,
    )
    assert sim['ultimo_voo'] == f'{ANO}-06-01'
    assert data['simuladores']['por_funcao'] == []
    assert [
        (p['projeto'], p['is_sim'], p['tvoo']) for p in data['por_projeto']
    ] == [('S8', True, 300)]
    assert data['por_projeto'][0]['horas_cadastro'] == 300


async def test_ano_anterior_ao_cadastro_sem_por_projeto_e_quadros_presentes(
    client, session, trip_user, trip_token, refs
):
    """Foco 4: a seção por projeto vem nula com o motivo; o resto responde
    com as etapas do ano."""
    user, trip = trip_user
    await cadastrar(
        session,
        user.id,
        date(ANO + 1, 7, 1),
        ('C8', 60000, 600, date(ANO + 1, 6, 1)),
    )
    await etapa(session, refs, trip.id)
    await session.commit()

    data = await relatorio(client, trip.id, trip_token)
    assert data['por_projeto'] is None
    assert data['por_projeto_motivo'] == MOTIVO
    assert data['data_cadastro'] == f'{ANO + 1}-07-01'
    assert data['aeronaves']['total']['tvoo'] == 120
    assert data['aeronaves']['total']['sem_regime'] == 120
    assert data['aeronaves']['por_funcao'][0]['tvoo'] == 120


async def test_ano_posterior_ao_cadastro_nao_soma_horas_no_ano(
    client, session, trip_user, trip_token, refs
):
    user, trip = trip_user
    await cadastrar(
        session,
        user.id,
        date(ANO - 1, 7, 1),
        ('C8', 60000, 600, date(ANO - 1, 6, 1)),
    )
    await etapa(session, refs, trip.id)
    await session.commit()

    data = await relatorio(client, trip.id, trip_token)
    assert data['data_cadastro'] == f'{ANO - 1}-07-01'
    assert data['por_projeto_motivo'] is None
    assert data['aeronaves']['total']['tvoo'] == 120
    assert [
        (p['projeto'], p['tvoo'], p['horas_cadastro'])
        for p in data['por_projeto']
    ] == [('C8', 120, 0)]


async def test_hoje_e_o_dia_utc(
    client, session, trip_user, trip_token, refs, congelar
):
    """Foco 5: às 22h30 de Brasília o dia Zulu já é o seguinte, e o voo
    da noite (gravado com a data Zulu) entra no total e no último voo. O
    dia seguinte ao "hoje" Zulu é o teto: fica fora de tudo."""
    congelar(datetime(2026, 12, 10, 1, 30, tzinfo=UTC))
    _, trip = trip_user
    await etapa(session, refs, trip.id, data=date(2026, 12, 9))
    await etapa(session, refs, trip.id, data=date(2026, 12, 10))
    await etapa(session, refs, trip.id, data=date(2026, 12, 11))
    await session.commit()

    data = await relatorio(client, trip.id, trip_token, ano=2026)
    total = data['aeronaves']['total']
    assert total['tvoo'] == 240
    assert total['etapas'] == 2
    assert total['ultimo_voo'] == '2026-12-10'
    assert data['por_projeto'][0]['tvoo'] == 240
    assert data['por_projeto'][0]['ultimo_voo'] == '2026-12-10'


async def test_hoje_e_o_teto_com_cadastro_no_proprio_dia(
    client, session, trip_user, trip_token, refs, congelar
):
    """Cadastro em 10/12 com "hoje" 10/12: a etapa do dia 10 soma, a do
    dia 9 está no saldo e a do dia 11 ainda não ocorreu."""
    congelar(datetime(2026, 12, 10, 1, 30, tzinfo=UTC))
    user, trip = trip_user
    await cadastrar(
        session,
        user.id,
        date(2026, 12, 10),
        ('C8', 60000, 0, date(2026, 12, 9)),
    )
    await etapa(session, refs, trip.id, data=date(2026, 12, 9))
    await etapa(session, refs, trip.id, data=date(2026, 12, 10))
    await etapa(session, refs, trip.id, data=date(2026, 12, 11))
    await session.commit()

    data = await relatorio(client, trip.id, trip_token, ano=2026)
    total = data['aeronaves']['total']
    assert total['tvoo'] == 120
    assert total['etapas'] == 1
    assert total['ultimo_voo'] == '2026-12-10'
    [c8] = data['por_projeto']
    assert (c8['projeto'], c8['tvoo'], c8['ultimo_voo']) == (
        'C8',
        120,
        '2026-12-10',
    )


async def test_ano_futuro_devolve_quadros_zerados_e_por_projeto_vazio(
    client, session, trip_user, trip_token, refs, congelar
):
    congelar(datetime(2026, 6, 15, 12, 0, tzinfo=UTC))
    _, trip = trip_user
    await etapa(session, refs, trip.id, data=date(2027, 1, 10))
    await session.commit()

    data = await relatorio(client, trip.id, trip_token, ano=2027)
    assert data['ano'] == 2027
    for bloco in ('aeronaves', 'simuladores'):
        assert data[bloco]['total']['tvoo'] == 0
        assert data[bloco]['total']['etapas'] == 0
        assert data[bloco]['total']['ultimo_voo'] is None
        assert data[bloco]['por_funcao'] == []
        assert data[bloco]['por_aeronave_funcao'] == []
    assert data['por_projeto'] == []
    assert data['por_projeto_motivo'] is None


async def test_quadro_pela_marca_da_missao_e_projeto_pela_marca_do_projeto(
    client, session, trip_user, trip_token, refs
):
    """Missão e projeto podem divergir: o quadro segue `is_simulador` da
    missão; `por_projeto`, o projeto da aeronave com o `is_sim` dele."""
    _, trip = trip_user
    await etapa(session, refs, trip.id, data=date(ANO, 3, 10))
    # Missão de simulador numa aeronave de projeto real (C8).
    await etapa(
        session, refs, trip.id, data=date(ANO, 3, 11), sim=True, anv='2870'
    )
    # Missão de aeronave num projeto de simulador (S8).
    await etapa(session, refs, trip.id, data=date(ANO, 3, 12), anv='9970')
    await session.commit()

    data = await relatorio(client, trip.id, trip_token)
    assert data['aeronaves']['total']['tvoo'] == 240
    assert data['aeronaves']['total']['etapas'] == 2
    assert data['simuladores']['total']['tvoo'] == 120
    assert data['simuladores']['total']['etapas'] == 1
    assert [
        (p['projeto'], p['is_sim'], p['tvoo']) for p in data['por_projeto']
    ] == [('C8', False, 240), ('S8', True, 120)]
    assert (
        sum(p['tvoo'] for p in data['por_projeto'])
        == data['aeronaves']['total']['tvoo']
        + data['simuladores']['total']['tvoo']
    )


async def test_nome_da_funcao_e_o_da_org_ativa_nao_o_de_outra_org(
    client, session, trip_user, trip_token, refs, vinculo_1gt
):
    _, trip = trip_user
    custom = {('11gt', 'lm'): 'Nome local', ('1gt', 'pil'): 'Nome da outra'}
    for (uae, cod), nome in custom.items():
        fu = await session.scalar(
            select(FuncaoUae).where(
                FuncaoUae.uae == uae, FuncaoUae.func_cod == cod
            )
        )
        fu.nome_custom = nome
    await etapa(session, refs, trip.id, funcoes=('lm', 'pil'))
    await etapa(
        session,
        refs,
        vinculo_1gt,
        org='1gt',
        funcoes=('pil',),
        data=date(ANO, 4, 1),
    )
    await session.commit()

    data = await relatorio(client, trip.id, trip_token)
    nomes = {r['func']: r['nome'] for r in data['aeronaves']['por_funcao']}
    assert nomes == {'lm': 'Nome local', 'pil': 'Piloto'}
    nomes = {
        r['func']: r['nome'] for r in data['aeronaves']['por_aeronave_funcao']
    }
    assert nomes == {'lm': 'Nome local', 'pil': 'Piloto'}
    assert 'Nome da outra' not in str(data)


def test_por_projeto_ordena_o_modelo_sem_distinguir_caixa():
    def linha(id_, projeto, modelo, is_sim=False):
        return SimpleNamespace(
            id=id_,
            data=date(ANO, 3, 10),
            tvoo=60,
            diurno=0,
            noturno=0,
            nvg=0,
            projeto=projeto,
            modelo=modelo,
            proj_is_sim=is_sim,
        )

    etapas = [
        linha(1, 'A1', 'KC-390'),
        linha(2, 'B1', 'c-130'),
        linha(3, 'D1', 'Sim b', is_sim=True),
    ]
    saldos = [SaldoAno('E1', 'sim A', True, 10, None)]
    assert [p.modelo for p in apurar_por_projeto(etapas, saldos)] == [
        'c-130',
        'KC-390',
        'sim A',
        'Sim b',
    ]


async def test_duas_funcoes_e_dois_vinculos_na_mesma_etapa(
    client, session, trip_user, trip_token, refs, vinculo_1gt
):
    """O total conta a etapa uma vez; `por_funcao`, uma vez por função."""
    _, trip = trip_user
    # Só este vínculo ocupa posição que credita pouso.
    etapa_id = await etapa(session, refs, trip.id, funcoes=('lm',), bordo='1P')
    # A mesma etapa pelo vínculo da '1gt' (só montável direto no banco).
    session.add_all([
        TripEtapa(
            etapa_id=etapa_id, trip_id=vinculo_1gt, func='ml', func_bordo='AC'
        ),
        TripEtapa(
            etapa_id=etapa_id, trip_id=vinculo_1gt, func='lm', func_bordo='AC'
        ),
    ])
    await session.commit()

    data = await relatorio(client, trip.id, trip_token)
    total = data['aeronaves']['total']
    assert (total['tvoo'], total['etapas'], total['pousos']) == (120, 1, 2)
    assert {r['func']: r['tvoo'] for r in data['aeronaves']['por_funcao']} == {
        'lm': 120,
        'ml': 120,
    }
    assert [(p['projeto'], p['tvoo']) for p in data['por_projeto']] == [
        ('C8', 120)
    ]


async def test_ultimo_voo_do_cadastro_mais_recente_que_as_etapas(
    client, session, trip_user, trip_token, refs
):
    user, trip = trip_user
    await cadastrar(
        session, user.id, date(ANO, 7, 1), ('C8', 60000, 600, date(ANO, 6, 20))
    )
    # Anteriores à data de cadastro (uma mais recente que o saldo): não
    # concorrem.
    await etapa(session, refs, trip.id, data=date(ANO, 6, 30))
    await etapa(session, refs, trip.id, data=date(ANO, 5, 1))
    await session.commit()

    data = await relatorio(client, trip.id, trip_token)
    assert data['aeronaves']['total']['ultimo_voo'] == f'{ANO}-06-20'
    assert data['aeronaves']['total']['tvoo'] == 600
    assert data['por_projeto'][0]['ultimo_voo'] == f'{ANO}-06-20'


@pytest.mark.parametrize('sim', [False, True])
@pytest.mark.parametrize(
    ('func', 'bordo', 'pousos'),
    [
        ('pil', '1P', 3),
        ('pil', 'IN', 3),
        ('pil', 'AL', 3),
        ('pil', '2P', 0),
        ('pil', 'O3', 0),
        ('oe', 'O3', 0),
        ('mc', 'IC', 0),
        ('lm', 'AC', 0),
    ],
)
async def test_pousos_so_para_1p_in_e_al(
    client, session, trip_user, trip_token, refs, sim, func, bordo, pousos
):
    _, trip = trip_user
    await etapa(
        session,
        refs,
        trip.id,
        sim=sim,
        funcoes=(func,),
        bordo=bordo,
        pousos=3,
    )
    await session.commit()

    data = await relatorio(client, trip.id, trip_token)
    resumo = data['simuladores' if sim else 'aeronaves']
    for row in [
        resumo['total'],
        *resumo['por_funcao'],
        *resumo['por_aeronave_funcao'],
    ]:
        assert (row['pousos'], row['etapas'], row['tvoo']) == (pousos, 1, 120)


@pytest.mark.parametrize('bordo_1gt', ['1P', 'IN', 'AL'])
async def test_pouso_creditado_por_um_so_dos_vinculos(
    client, session, trip_user, trip_token, refs, vinculo_1gt, bordo_1gt
):
    """Uma posição que credita basta, por qualquer vínculo; a etapa e os
    pousos contam uma vez, também na função sem crédito."""
    _, trip = trip_user
    etapa_id = await etapa(session, refs, trip.id, funcoes=('oe',), bordo='O3')
    session.add(
        TripEtapa(
            etapa_id=etapa_id,
            trip_id=vinculo_1gt,
            func='pil',
            func_bordo=bordo_1gt,
        )
    )
    # Segunda etapa sem crédito: horas e etapas seguem contando.
    await etapa(
        session,
        refs,
        trip.id,
        data=date(ANO, 3, 11),
        funcoes=('pil',),
        bordo='2P',
    )
    await session.commit()

    data = await relatorio(client, trip.id, trip_token)
    total = data['aeronaves']['total']
    assert (total['pousos'], total['etapas'], total['tvoo']) == (2, 2, 240)
    assert {
        r['func']: (r['pousos'], r['etapas'])
        for r in data['aeronaves']['por_funcao']
    } == {'oe': (2, 1), 'pil': (2, 2)}


@pytest.mark.parametrize(
    ('meu_bordo', 'bordo_do_outro', 'pousos'),
    [('2P', '1P', 0), ('1P', '2P', 2)],
)
async def test_posicao_de_outra_pessoa_nao_muda_o_credito(
    client,
    session,
    trip_user,
    trip_token,
    outro_trip,
    refs,
    meu_bordo,
    bordo_do_outro,
    pousos,
):
    _, trip = trip_user
    _, colega = outro_trip
    etapa_id = await etapa(
        session, refs, trip.id, funcoes=('pil',), bordo=meu_bordo
    )
    session.add(
        TripEtapa(
            etapa_id=etapa_id,
            trip_id=colega.id,
            func='pil',
            func_bordo=bordo_do_outro,
        )
    )
    await session.commit()

    total = (await relatorio(client, trip.id, trip_token))['aeronaves'][
        'total'
    ]
    assert (total['pousos'], total['etapas'], total['tvoo']) == (
        pousos,
        1,
        120,
    )
