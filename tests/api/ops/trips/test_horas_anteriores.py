"""Cadastro de horas anteriores: `/ops/trips/{trip_id}/horas-anteriores`.

O cadastro é da pessoa (`user_id`); a rota fica no contexto do tripulante
da organização ativa. Postura de token: caminho feliz com `token` (admin na
'11gt'); negação com `token_sem_perm`, `conceder` ou o token do próprio
tripulante sem grants.
"""

import asyncio
import json
from datetime import UTC, date, datetime, time
from http import HTTPStatus

import pytest
from fastapi import HTTPException
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from fcontrol_api.models.estatistica.etapa import Etapa, Missao, TripEtapa
from fcontrol_api.models.estatistica.horas_anteriores import (
    HorasAntCadastro,
    HorasAntLinha,
)
from fcontrol_api.models.security.logs import UserActionLog
from fcontrol_api.models.security.resources import UserRole
from fcontrol_api.models.shared.aeronaves import Aeronave
from fcontrol_api.models.shared.tripulantes import Tripulante
from fcontrol_api.models.shared.users import User
from fcontrol_api.routers.ops.horas_anteriores import (
    delete_horas_anteriores,
    put_horas_anteriores,
)
from fcontrol_api.schemas.estatistica.horas_anteriores import HorasAntIn
from tests.concorrencia import aguardar_lock, encerrar, pid
from tests.factories import TripFactory, UserFactory

pytestmark = pytest.mark.anyio

RECURSO_LOG = 'estatistica.horas_anteriores'
CADASTRO = {
    'data_cadastro': '2026-01-01',
    'linhas': [
        {
            'projeto': 'C8',
            'min_total': 60000,
            'min_ano': 0,
            'ultimo_voo': '2025-12-20',
        },
        {
            'projeto': 'S8',
            'min_total': 3000,
            'min_ano': 0,
            'ultimo_voo': '2025-11-03',
        },
    ],
}
SO_C8 = {'data_cadastro': '2026-01-01', 'linhas': CADASTRO['linhas'][:1]}


def url(trip_id):
    return f'/ops/trips/{trip_id}/horas-anteriores'


def auth(token):
    return {'Authorization': f'Bearer {token}'}


async def chamar(client, metodo, trip_id, token, corpo=None):
    if metodo == 'PUT':
        return await client.put(
            url(trip_id), json=corpo or CADASTRO, headers=auth(token)
        )
    return await client.request(metodo, url(trip_id), headers=auth(token))


@pytest.fixture
def relogio(monkeypatch):
    """Hoje = 2026-12-10 no dia UTC (ainda 09/12 em Brasília).

    Relógio parado só no módulo do schema, onde mora a regra de "data não
    futura" (não `freeze_time`, que troca o `datetime` global).
    """

    class RelogioParado(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 12, 10, 1, 30, tzinfo=UTC)

    monkeypatch.setattr(
        'fcontrol_api.schemas.estatistica.horas_anteriores.datetime',
        RelogioParado,
    )


@pytest.fixture
async def pessoa(session):
    """Militar com vínculo de tripulante ativo na '11gt'."""
    user = UserFactory(unidade='11gt')
    user.active = True
    session.add(user)
    await session.flush()
    trip = TripFactory(user_id=user.id, uae='11gt', active=True)
    session.add(trip)
    await session.commit()
    return user, trip


@pytest.fixture
async def vinculo_1gt(session, pessoa):
    """A mesma pessoa, também tripulante ativo na '1gt'."""
    user, _ = pessoa
    trip = TripFactory(user_id=user.id, uae='1gt', active=True, proj='c-130')
    session.add(trip)
    await session.commit()
    return trip


@pytest.fixture
async def token_1gt(session, users, make_org_token):
    """O mesmo ator do `token`, admin também na '1gt'."""
    user, _ = users
    session.add(UserRole(user_id=user.id, role_id=1, organizacao_id='1gt'))
    await session.commit()
    return await make_org_token(user, active_org='1gt')


@pytest.fixture
async def aeronaves(session):
    session.add_all([
        Aeronave(matricula='2870', active=True, sit='DI', obs=None),
        Aeronave(
            matricula='9970', active=True, sit='DI', obs=None, projeto='S8'
        ),
        Aeronave(
            matricula='2470', active=True, sit='DI', obs=None, projeto='C1'
        ),
    ])
    await session.flush()


async def etapa(session, trip_id, *, anv, data, org='11gt'):
    missao = Missao(
        titulo='104', obs=None, uae=org, is_simulador=anv == '9970'
    )
    session.add(missao)
    await session.flush()
    voo = Etapa(
        missao_id=missao.id,
        obs=None,
        data=data,
        origem='SBGL',
        destino='SBBR',
        dep=time(10),
        arr=time(12),
        anv=anv,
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
    session.add(voo)
    await session.flush()
    session.add(
        TripEtapa(
            etapa_id=voo.id, trip_id=trip_id, func='pil', func_bordo='1P'
        )
    )
    await session.commit()


async def logs_da_pessoa(session, user_id):
    rows = await session.scalars(
        select(UserActionLog)
        .where(
            UserActionLog.resource == RECURSO_LOG,
            UserActionLog.resource_id == user_id,
        )
        .order_by(UserActionLog.id)
    )
    return list(rows.all())


# ── Leitura e gravação ───────────────────────────────────────────


async def test_get_sem_cadastro_devolve_vazio_e_catalogo(
    client, pessoa, token
):
    _, trip = pessoa
    resp = await client.get(url(trip.id), headers=auth(token))
    assert resp.status_code == HTTPStatus.OK
    data = resp.json()['data']
    assert data['data_cadastro'] is None
    assert data['obs'] is None
    assert data['linhas'] == []
    assert data['avisos'] == []
    catalogo = {p['projeto']: p for p in data['catalogo']}
    # C1 (c-130) não é operado pela '11gt': o catálogo é o global.
    assert {'C8', 'S8', 'C1'} <= set(catalogo)
    assert catalogo['S8']['is_sim'] is True
    assert catalogo['C8']['is_sim'] is False
    ordem = [(p['is_sim'], p['modelo']) for p in data['catalogo']]
    assert ordem == sorted(ordem)


async def test_put_cria_e_get_devolve_linhas_com_modelo(client, pessoa, token):
    _, trip = pessoa
    resp = await client.put(url(trip.id), json=CADASTRO, headers=auth(token))
    assert resp.status_code == HTTPStatus.OK
    assert resp.json()['data']['data_cadastro'] == '2026-01-01'

    resp = await client.get(url(trip.id), headers=auth(token))
    assert resp.status_code == HTTPStatus.OK
    data = resp.json()['data']
    assert data['data_cadastro'] == '2026-01-01'
    assert data['avisos'] == []
    assert data['catalogo']
    linhas = {li['projeto']: li for li in data['linhas']}
    assert set(linhas) == {'C8', 'S8'}
    assert linhas['C8']['modelo'].upper() == 'KC-390'
    assert linhas['C8']['is_sim'] is False
    assert linhas['C8']['min_total'] == 60000
    assert linhas['C8']['ultimo_voo'] == '2025-12-20'
    assert linhas['S8']['modelo'].upper() == 'SIM KC-390'
    assert linhas['S8']['is_sim'] is True


async def test_segundo_put_substitui_o_cadastro_inteiro(client, pessoa, token):
    _, trip = pessoa
    primeiro = {**CADASTRO, 'obs': 'Extrato do sistema oficial'}
    resp = await client.put(url(trip.id), json=primeiro, headers=auth(token))
    assert resp.status_code == HTTPStatus.OK
    assert resp.json()['data']['obs'] == 'Extrato do sistema oficial'

    segundo = {
        'data_cadastro': '2026-06-01',
        'linhas': [
            {
                'projeto': 'C8',
                'min_total': 61000,
                'min_ano': 1000,
                'ultimo_voo': '2026-05-30',
            }
        ],
    }
    resp = await client.put(url(trip.id), json=segundo, headers=auth(token))
    assert resp.status_code == HTTPStatus.OK

    data = (await client.get(url(trip.id), headers=auth(token))).json()['data']
    assert data['data_cadastro'] == '2026-06-01'
    assert data['obs'] is None
    assert [li['projeto'] for li in data['linhas']] == ['C8']
    assert data['linhas'][0]['min_ano'] == 1000


async def test_put_com_lista_vazia_grava_so_a_data(client, pessoa, token):
    _, trip = pessoa
    corpo = {'data_cadastro': '2026-01-01', 'linhas': []}
    resp = await client.put(url(trip.id), json=corpo, headers=auth(token))
    assert resp.status_code == HTTPStatus.OK
    data = resp.json()['data']
    assert data['data_cadastro'] == '2026-01-01'
    assert data['linhas'] == []


async def test_obs_so_com_espacos_vira_none(client, pessoa, token):
    _, trip = pessoa
    corpo = {**CADASTRO, 'obs': '   '}
    resp = await client.put(url(trip.id), json=corpo, headers=auth(token))
    assert resp.status_code == HTTPStatus.OK
    assert resp.json()['data']['obs'] is None


@pytest.mark.parametrize(
    ('tamanho', 'status'),
    [(500, HTTPStatus.OK), (501, HTTPStatus.UNPROCESSABLE_ENTITY)],
)
async def test_obs_ate_500_caracteres(client, pessoa, token, tamanho, status):
    _, trip = pessoa
    corpo = {**CADASTRO, 'obs': 'x' * tamanho}
    resp = await client.put(url(trip.id), json=corpo, headers=auth(token))
    assert resp.status_code == status


async def test_delete_apaga_e_get_volta_vazio(client, pessoa, token):
    _, trip = pessoa
    await client.put(url(trip.id), json=CADASTRO, headers=auth(token))

    resp = await client.delete(url(trip.id), headers=auth(token))
    assert resp.status_code == HTTPStatus.OK

    data = (await client.get(url(trip.id), headers=auth(token))).json()['data']
    assert data['data_cadastro'] is None
    assert data['linhas'] == []


async def test_delete_sem_cadastro_404(client, pessoa, token):
    _, trip = pessoa
    resp = await client.delete(url(trip.id), headers=auth(token))
    assert resp.status_code == HTTPStatus.NOT_FOUND
    assert resp.json()['message'] == 'Cadastro de horas não encontrado'


# ── Validações (422) ─────────────────────────────────────────────


def _cadastro(data_cadastro='2026-07-01', **linha):
    base = {
        'projeto': 'C8',
        'min_total': 60000,
        'min_ano': 600,
        'ultimo_voo': '2026-06-30',
    }
    return {'data_cadastro': data_cadastro, 'linhas': [{**base, **linha}]}


@pytest.mark.parametrize(
    'corpo',
    [
        pytest.param(_cadastro('2026-12-11'), id='data_amanha_utc'),
        pytest.param(
            _cadastro('2019-12-31', min_ano=0, ultimo_voo='2019-12-30'),
            id='data_antes_de_2020',
        ),
        pytest.param(_cadastro(min_total=500), id='min_ano_maior_que_total'),
        pytest.param(_cadastro(min_total=3_000_001), id='min_total_acima'),
        pytest.param(
            _cadastro(min_total=-1, min_ano=0, ultimo_voo=None),
            id='min_total_negativo',
        ),
        pytest.param(
            _cadastro(ultimo_voo='2026-07-01'), id='ultimo_voo_na_data'
        ),
        pytest.param(
            _cadastro(ultimo_voo='2025-12-31'),
            id='min_ano_com_ultimo_voo_de_outro_ano',
        ),
        pytest.param(_cadastro(ultimo_voo=None), id='min_ano_sem_ultimo_voo'),
        pytest.param(
            {
                'data_cadastro': '2026-07-01',
                'linhas': [
                    _cadastro()['linhas'][0],
                    _cadastro(min_total=70000)['linhas'][0],
                ],
            },
            id='projeto_repetido',
        ),
        pytest.param(_cadastro(projeto='ZZ'), id='projeto_fora_do_catalogo'),
    ],
)
async def test_validacoes_do_put(client, pessoa, token, relogio, corpo):
    _, trip = pessoa
    resp = await client.put(url(trip.id), json=corpo, headers=auth(token))
    assert resp.status_code == HTTPStatus.UNPROCESSABLE_ENTITY
    data = (await client.get(url(trip.id), headers=auth(token))).json()['data']
    assert data['data_cadastro'] is None


async def test_cadastro_valido_de_referencia_passa(
    client, pessoa, token, relogio
):
    """A base dos casos de 422 é válida: cada caso quebra uma regra só."""
    _, trip = pessoa
    resp = await client.put(
        url(trip.id), json=_cadastro(), headers=auth(token)
    )
    assert resp.status_code == HTTPStatus.OK


@pytest.mark.parametrize(
    'corpo',
    [
        pytest.param(
            {'data_cadastro': '2020-01-01', 'linhas': []},
            id='data_minima',
        ),
        pytest.param(_cadastro(min_total=3_000_000), id='min_total_teto'),
        # Voo no ano não obriga a informar horas no ano.
        pytest.param(_cadastro(min_ano=0), id='min_ano_zero_com_voo_no_ano'),
    ],
)
async def test_bordas_aceitas(client, pessoa, token, relogio, corpo):
    _, trip = pessoa
    resp = await client.put(url(trip.id), json=corpo, headers=auth(token))
    assert resp.status_code == HTTPStatus.OK


@pytest.mark.parametrize('projeto', ['C', 'C8X'])
async def test_projeto_com_tamanho_diferente_de_2_e_422(
    client, pessoa, token, relogio, projeto
):
    _, trip = pessoa
    resp = await client.put(
        url(trip.id), json=_cadastro(projeto=projeto), headers=auth(token)
    )
    assert resp.status_code == HTTPStatus.UNPROCESSABLE_ENTITY
    # Barrado no schema, não no catálogo (que também responderia 422).
    assert 'body.linhas.0.projeto' in resp.json()['errors']


async def test_mais_de_50_linhas_e_422(client, pessoa, token, relogio):
    _, trip = pessoa
    linhas = [
        {
            'projeto': f'{chr(65 + i // 26)}{chr(65 + i % 26)}',
            'min_total': 60,
            'min_ano': 0,
        }
        for i in range(51)
    ]
    corpo = {'data_cadastro': '2026-07-01', 'linhas': linhas}
    resp = await client.put(url(trip.id), json=corpo, headers=auth(token))
    assert resp.status_code == HTTPStatus.UNPROCESSABLE_ENTITY
    assert 'body.linhas' in resp.json()['errors']


async def test_data_de_hoje_no_dia_utc_e_aceita(
    client, pessoa, token, relogio
):
    """01:30Z de 10/12 ainda é 09/12 em Brasília: vale o dia UTC."""
    _, trip = pessoa
    corpo = {'data_cadastro': '2026-12-10', 'linhas': []}
    resp = await client.put(url(trip.id), json=corpo, headers=auth(token))
    assert resp.status_code == HTTPStatus.OK


# ── Aviso de projeto esquecido (foco 1) ─────────────────────────


async def test_aviso_lista_projeto_com_etapa_anterior_sem_linha(
    client, session, pessoa, token, aeronaves
):
    _, trip = pessoa
    await etapa(session, trip.id, anv='9970', data=date(2025, 12, 10))
    await etapa(session, trip.id, anv='2870', data=date(2025, 12, 11))

    resp = await client.put(url(trip.id), json=SO_C8, headers=auth(token))
    assert resp.status_code == HTTPStatus.OK
    avisos = resp.json()['data']['avisos']
    assert [a['projeto'] for a in avisos] == ['S8']
    assert avisos[0]['is_sim'] is True
    assert avisos[0]['modelo'].upper() == 'SIM KC-390'

    # O aviso é só da resposta do PUT.
    resp = await client.get(url(trip.id), headers=auth(token))
    assert resp.json()['data']['avisos'] == []

    resp = await client.put(url(trip.id), json=CADASTRO, headers=auth(token))
    assert resp.status_code == HTTPStatus.OK
    assert resp.json()['data']['avisos'] == []


async def test_aviso_com_cadastro_sem_linhas_lista_todos_os_projetos(
    client, session, pessoa, token, aeronaves
):
    """Lista vazia não pode virar `NOT IN ()` que exclui tudo."""
    _, trip = pessoa
    await etapa(session, trip.id, anv='9970', data=date(2025, 12, 10))
    await etapa(session, trip.id, anv='2870', data=date(2025, 12, 11))
    corpo = {'data_cadastro': '2026-01-01', 'linhas': []}
    resp = await client.put(url(trip.id), json=corpo, headers=auth(token))
    assert resp.status_code == HTTPStatus.OK
    assert [a['projeto'] for a in resp.json()['data']['avisos']] == [
        'C8',
        'S8',
    ]


async def test_aviso_ignora_etapa_a_partir_da_data(
    client, session, pessoa, token, aeronaves
):
    _, trip = pessoa
    await etapa(session, trip.id, anv='9970', data=date(2026, 1, 1))
    resp = await client.put(url(trip.id), json=SO_C8, headers=auth(token))
    assert resp.status_code == HTTPStatus.OK
    assert resp.json()['data']['avisos'] == []


async def test_aviso_ignora_missao_de_outra_org(
    client, session, pessoa, vinculo_1gt, token, aeronaves
):
    """Etapa anterior em missão da '1gt' não revela nada à '11gt'."""
    _, trip = pessoa
    await etapa(
        session, vinculo_1gt.id, anv='2470', data=date(2025, 6, 1), org='1gt'
    )
    resp = await client.put(url(trip.id), json=SO_C8, headers=auth(token))
    assert resp.status_code == HTTPStatus.OK
    assert resp.json()['data']['avisos'] == []


async def test_aviso_considera_qualquer_vinculo_da_pessoa(
    client, session, pessoa, vinculo_1gt, token, aeronaves
):
    """Missão da '11gt' tripulada pelo vínculo da '1gt' ainda é da pessoa.

    Só montável inserindo `TripEtapa` direto (a API exige vínculo da
    organização da missão); trava o recorte por pessoa, não por vínculo.
    """
    _, trip = pessoa
    await etapa(session, vinculo_1gt.id, anv='9970', data=date(2025, 6, 1))
    resp = await client.put(url(trip.id), json=SO_C8, headers=auth(token))
    assert resp.status_code == HTTPStatus.OK
    assert [a['projeto'] for a in resp.json()['data']['avisos']] == ['S8']


# ── Pessoa com vínculo em duas organizações ─────────────────────


async def test_organizacao_sobrescreve_o_cadastro_da_outra(
    client, session, pessoa, vinculo_1gt, token, token_1gt
):
    user, trip = pessoa
    resp = await client.put(url(trip.id), json=CADASTRO, headers=auth(token))
    assert resp.status_code == HTTPStatus.OK

    segundo = {'data_cadastro': '2026-03-01', 'linhas': []}
    resp = await client.put(
        url(vinculo_1gt.id), json=segundo, headers=auth(token_1gt)
    )
    assert resp.status_code == HTTPStatus.OK

    for trip_id, tok in ((trip.id, token), (vinculo_1gt.id, token_1gt)):
        resp = await client.get(url(trip_id), headers=auth(tok))
        assert resp.status_code == HTTPStatus.OK
        data = resp.json()['data']
        assert data['data_cadastro'] == '2026-03-01'
        assert data['linhas'] == []

    logs = await logs_da_pessoa(session, user.id)
    assert len(logs) == 2
    depois = [json.loads(log.after) for log in logs]
    assert [(d['uae'], d['trip_id']) for d in depois] == [
        ('11gt', trip.id),
        ('1gt', vinculo_1gt.id),
    ]
    assert json.loads(logs[1].before)['data_cadastro'] == '2026-01-01'


# ── Acesso (foco 6) ─────────────────────────────────────────────


@pytest.mark.parametrize('metodo', ['GET', 'PUT', 'DELETE'])
async def test_contexto_sistema_400(client, pessoa, token_sistema, metodo):
    _, trip = pessoa
    resp = await chamar(client, metodo, trip.id, token_sistema)
    assert resp.status_code == HTTPStatus.BAD_REQUEST
    # O 400 do `ActiveOrg`, não o de vínculo inativo.
    assert resp.json()['message'] == (
        'Selecione uma organização ativa para acessar estes dados'
    )


@pytest.mark.parametrize('metodo', ['GET', 'PUT', 'DELETE'])
async def test_tripulante_de_outra_org_404(client, session, token, metodo):
    user = UserFactory(unidade='1gt')
    session.add(user)
    await session.flush()
    trip = TripFactory(user_id=user.id, uae='1gt', proj='c-130')
    session.add(trip)
    await session.commit()

    resp = await chamar(client, metodo, trip.id, token)
    assert resp.status_code == HTTPStatus.NOT_FOUND
    assert resp.json()['message'] == 'Tripulante não encontrado'


async def test_so_view_le_mas_nao_escreve(
    client, pessoa, ator, conceder, token_ator
):
    _, trip = pessoa
    await conceder(ator, 'ops.tripulantes', 'view')
    tok = await token_ator()

    resp = await client.get(url(trip.id), headers=auth(tok))
    assert resp.status_code == HTTPStatus.OK
    for metodo in ('PUT', 'DELETE'):
        resp = await chamar(client, metodo, trip.id, tok)
        assert resp.status_code == HTTPStatus.FORBIDDEN


@pytest.mark.parametrize('metodo', ['PUT', 'DELETE'])
async def test_vinculo_inativo_recusa_escrita(
    client, session, pessoa, token, metodo
):
    _, trip = pessoa
    trip.active = False
    await session.commit()
    resp = await chamar(client, metodo, trip.id, token)
    assert resp.status_code == HTTPStatus.BAD_REQUEST
    assert resp.json()['message'] == 'Tripulante inativo na organização'


async def test_vinculo_inativo_ainda_le(client, session, pessoa, token):
    """Só a escrita é barrada pelo vínculo inativo; a leitura continua."""
    _, trip = pessoa
    await client.put(url(trip.id), json=CADASTRO, headers=auth(token))
    trip.active = False
    await session.commit()
    resp = await client.get(url(trip.id), headers=auth(token))
    assert resp.status_code == HTTPStatus.OK
    assert resp.json()['data']['data_cadastro'] == '2026-01-01'


async def test_proprio_tripulante_le_sem_view_e_nao_escreve(
    client, pessoa, token, make_org_token, vincular_sem_permissao
):
    user, trip = pessoa
    await client.put(url(trip.id), json=CADASTRO, headers=auth(token))
    await vincular_sem_permissao(user, '11gt')
    tok = await make_org_token(user, ensure_role=False)

    resp = await client.get(url(trip.id), headers=auth(tok))
    assert resp.status_code == HTTPStatus.OK
    assert resp.json()['data']['data_cadastro'] == '2026-01-01'

    resp = await chamar(client, 'PUT', trip.id, tok)
    assert resp.status_code == HTTPStatus.FORBIDDEN


async def test_colega_sem_view_403(client, pessoa, token_sem_perm):
    _, trip = pessoa
    resp = await client.get(url(trip.id), headers=auth(token_sem_perm))
    assert resp.status_code == HTTPStatus.FORBIDDEN


# ── Auditoria ───────────────────────────────────────────────────


async def test_auditoria_guarda_o_cadastro_completo(
    client, session, users, pessoa, token
):
    ator, _ = users
    user, trip = pessoa
    primeiro = {**CADASTRO, 'obs': 'Extrato'}
    await client.put(url(trip.id), json=primeiro, headers=auth(token))
    await client.put(url(trip.id), json=SO_C8, headers=auth(token))
    resp = await client.delete(url(trip.id), headers=auth(token))
    assert resp.status_code == HTTPStatus.OK

    criacao, alteracao, exclusao = await logs_da_pessoa(session, user.id)
    assert [log.action for log in (criacao, alteracao, exclusao)] == [
        'update',
        'update',
        'delete',
    ]
    assert {log.user_id for log in (criacao, alteracao, exclusao)} == {ator.id}

    esperado_primeiro = {
        'uae': '11gt',
        'trip_id': trip.id,
        'data_cadastro': '2026-01-01',
        'obs': 'Extrato',
        'linhas': [
            {
                'projeto': 'C8',
                'min_total': 60000,
                'min_ano': 0,
                'ultimo_voo': '2025-12-20',
            },
            {
                'projeto': 'S8',
                'min_total': 3000,
                'min_ano': 0,
                'ultimo_voo': '2025-11-03',
            },
        ],
    }
    assert criacao.before is None
    assert json.loads(criacao.after) == esperado_primeiro
    assert json.loads(alteracao.before) == esperado_primeiro

    depois_alteracao = json.loads(alteracao.after)
    assert depois_alteracao['obs'] is None
    assert [li['projeto'] for li in depois_alteracao['linhas']] == ['C8']

    assert exclusao.after is None
    assert json.loads(exclusao.before) == depois_alteracao


# ── Concorrência: trava do cabeçalho ────────────────────────────

CABECALHO = 'estatistica.horas_ant_cadastros'
LINHA_C8 = {
    'projeto': 'C8',
    'min_total': 60000,
    'min_ano': 0,
    'ultimo_voo': '2025-12-20',
}


@pytest.fixture
async def pessoa_confirmada(session):
    """Pessoa e vínculo CONFIRMADOS, sem cadastro, visíveis a outras conexões.

    A `session` do teste nunca confirma (rollback no fim); as sessões
    concorrentes abaixo precisam do dado commitado, então a limpeza é
    explícita no teardown (inclusive do cadastro que o teste criar).
    """
    engine = session.bind.engine
    async with AsyncSession(engine, expire_on_commit=False) as setup:
        user = UserFactory(unidade='11gt')
        user.active = True
        setup.add(user)
        await setup.flush()
        trip = TripFactory(user_id=user.id, uae='11gt', active=True)
        setup.add(trip)
        await setup.commit()
    yield engine, user, trip
    async with AsyncSession(engine) as limpeza:
        await limpeza.execute(
            delete(UserActionLog).where(UserActionLog.user_id == user.id)
        )
        await limpeza.execute(
            delete(HorasAntCadastro).where(HorasAntCadastro.user_id == user.id)
        )
        await limpeza.execute(
            delete(Tripulante).where(Tripulante.id == trip.id)
        )
        await limpeza.execute(delete(User).where(User.id == user.id))
        await limpeza.commit()


@pytest.fixture
async def cadastro_confirmado(pessoa_confirmada):
    """A pessoa confirmada, com cadastro (cabeçalho e linha C8) confirmado."""
    engine, user, trip = pessoa_confirmada
    async with AsyncSession(engine) as setup:
        setup.add(
            HorasAntCadastro(
                user_id=user.id,
                data_cadastro=date(2026, 1, 1),
                obs='original',
            )
        )
        await setup.flush()
        setup.add(
            HorasAntLinha(
                user_id=user.id,
                projeto='C8',
                min_total=60000,
                min_ano=0,
                ultimo_voo=date(2025, 12, 20),
            )
        )
        await setup.commit()
    return engine, user, trip


async def _escrita_presa_no_cabecalho(engine, user_id, mexer, escrever):
    """Roda `escrever(b)` enquanto A segura a trava do cabeçalho.

    A faz `SELECT ... FOR UPDATE` no cabeçalho e `mexer(a)` sem confirmar.
    A escrita da B tem de ficar esperando A **no cabeçalho**: `aguardar_lock`
    exige o pid de A em `pg_blocking_pids(B)` e o lock de tupla de B em
    `horas_ant_cadastros`. Só então A confirma. Devolve o retorno da B; a
    exceção dela propaga.
    """
    async with (
        AsyncSession(engine, expire_on_commit=False) as a,
        AsyncSession(engine, expire_on_commit=False) as b,
        AsyncSession(engine) as observer,
    ):
        await a.get(HorasAntCadastro, user_id, with_for_update=True)
        await mexer(a)
        await a.flush()
        holder = await pid(a)
        waiter = await pid(b)
        tasks = []
        try:
            tasks.append(task := asyncio.create_task(escrever(b)))
            try:
                assert await aguardar_lock(
                    observer,
                    task,
                    pid=waiter,
                    bloqueador=holder,
                    tabela=CABECALHO,
                )
            finally:
                await a.commit()
            return await task
        finally:
            await encerrar(tasks)


async def _regravar_como_a(a, user_id):
    """O que um PUT da A faria: data, obs e linhas novas (sem confirmar)."""
    cab = await a.get(HorasAntCadastro, user_id)
    cab.data_cadastro = date(2026, 2, 1)
    cab.obs = 'de A'
    await a.execute(
        delete(HorasAntLinha).where(HorasAntLinha.user_id == user_id)
    )
    a.add(
        HorasAntLinha(
            user_id=user_id,
            projeto='S8',
            min_total=3000,
            min_ano=0,
            ultimo_voo=date(2025, 11, 3),
        )
    )


def _estado_de_a(trip_id):
    """O cadastro que `_regravar_como_a` deixa, como a auditoria o grava."""
    return {
        'uae': '11gt',
        'trip_id': trip_id,
        'data_cadastro': '2026-02-01',
        'obs': 'de A',
        'linhas': [
            {
                'projeto': 'S8',
                'min_total': 3000,
                'min_ano': 0,
                'ultimo_voo': '2025-11-03',
            }
        ],
    }


async def test_put_espera_a_trava_e_audita_o_estado_pos_trava(
    cadastro_confirmado,
):
    """Dois PUTs no mesmo cadastro existente se serializam no cabeçalho.

    A muda data, obs e linhas sem confirmar; o PUT da B espera no
    `SELECT ... FOR UPDATE` do cabeçalho, ANTES de ler o `before`, e
    audita o estado que A confirmou. Sem a trava, B leria o estado antigo
    (e esperaria só no `DELETE` das linhas, outra tabela).
    """
    engine, user, trip = cadastro_confirmado
    payload = HorasAntIn.model_validate({
        'data_cadastro': '2026-03-01',
        'linhas': [LINHA_C8],
    })
    resp = await _escrita_presa_no_cabecalho(
        engine,
        user.id,
        lambda a: _regravar_como_a(a, user.id),
        lambda b: put_horas_anteriores(
            trip_id=trip.id,
            payload=payload,
            session=b,
            active_org='11gt',
            user=user,
        ),
    )
    assert resp.data.data_cadastro == date(2026, 3, 1)

    async with AsyncSession(engine) as check:
        log = await check.scalar(
            select(UserActionLog).where(
                UserActionLog.resource == RECURSO_LOG,
                UserActionLog.resource_id == user.id,
            )
        )
        assert json.loads(log.before) == _estado_de_a(trip.id)
        projetos = await check.scalars(
            select(HorasAntLinha.projeto).where(
                HorasAntLinha.user_id == user.id
            )
        )
        assert list(projetos) == ['C8']


async def test_put_apos_exclusao_concorrente_recria_sem_500(
    cadastro_confirmado,
):
    """PUT × DELETE: a exclusão confirmada na espera vira criação.

    Sem a trava, o PUT leria o cabeçalho antigo e o `UPDATE` dele afetaria
    0 linhas (`StaleDataError` → 500).
    """
    engine, user, trip = cadastro_confirmado
    payload = HorasAntIn.model_validate({
        'data_cadastro': '2026-03-01',
        'linhas': [LINHA_C8],
    })
    resp = await _escrita_presa_no_cabecalho(
        engine,
        user.id,
        lambda a: a.execute(
            delete(HorasAntCadastro).where(HorasAntCadastro.user_id == user.id)
        ),
        lambda b: put_horas_anteriores(
            trip_id=trip.id,
            payload=payload,
            session=b,
            active_org='11gt',
            user=user,
        ),
    )
    assert resp.data.data_cadastro == date(2026, 3, 1)

    async with AsyncSession(engine) as check:
        log = await check.scalar(
            select(UserActionLog).where(
                UserActionLog.resource == RECURSO_LOG,
                UserActionLog.resource_id == user.id,
            )
        )
        assert log.before is None
        cab = await check.get(HorasAntCadastro, user.id)
        assert cab.data_cadastro == date(2026, 3, 1)


async def test_delete_apos_exclusao_concorrente_404(cadastro_confirmado):
    """Dois DELETEs: o segundo espera a trava e não acha mais o cadastro."""
    engine, user, trip = cadastro_confirmado
    with pytest.raises(HTTPException) as erro:
        await _escrita_presa_no_cabecalho(
            engine,
            user.id,
            lambda a: a.execute(
                delete(HorasAntCadastro).where(
                    HorasAntCadastro.user_id == user.id
                )
            ),
            lambda b: delete_horas_anteriores(
                trip_id=trip.id, session=b, active_org='11gt', user=user
            ),
        )
    assert erro.value.status_code == HTTPStatus.NOT_FOUND
    assert erro.value.detail == 'Cadastro de horas não encontrado'


async def test_delete_espera_put_e_audita_o_estado_pos_trava(
    cadastro_confirmado,
):
    """PUT segura, DELETE espera: o `before` do DELETE é o estado da A.

    A regrava o cadastro sem confirmar; o DELETE da B espera no
    `SELECT ... FOR UPDATE` do cabeçalho e só lê o cadastro depois que A
    confirma.
    """
    engine, user, trip = cadastro_confirmado
    await _escrita_presa_no_cabecalho(
        engine,
        user.id,
        lambda a: _regravar_como_a(a, user.id),
        lambda b: delete_horas_anteriores(
            trip_id=trip.id, session=b, active_org='11gt', user=user
        ),
    )

    async with AsyncSession(engine) as check:
        log = await check.scalar(
            select(UserActionLog).where(
                UserActionLog.resource == RECURSO_LOG,
                UserActionLog.resource_id == user.id,
            )
        )
        assert log.action == 'delete'
        assert json.loads(log.before) == _estado_de_a(trip.id)
        assert await check.get(HorasAntCadastro, user.id) is None


async def test_put_criando_cabecalho_concorrente_409(pessoa_confirmada):
    """Dois PUTs criando o cabeçalho da mesma pessoa: o segundo leva 409.

    A insere o cabeçalho sem confirmar. O PUT da B não acha o que travar
    (a linha de A não é visível), e o INSERT dele espera A **no índice da
    PK** — espera pela transação de A, não lock de tupla, por isso
    `aguardar_lock` sem `tabela`. A confirma; a PK recusa B, que responde
    409 sem deixar log nem linha.
    """
    engine, user, trip = pessoa_confirmada
    payload = HorasAntIn.model_validate({
        'data_cadastro': '2026-03-01',
        'linhas': [LINHA_C8],
    })
    async with (
        AsyncSession(engine, expire_on_commit=False) as a,
        AsyncSession(engine, expire_on_commit=False) as b,
        AsyncSession(engine) as observer,
    ):
        a.add(
            HorasAntCadastro(
                user_id=user.id, data_cadastro=date(2026, 2, 1), obs='de A'
            )
        )
        await a.flush()
        holder = await pid(a)
        waiter = await pid(b)
        tasks = []
        try:
            tasks.append(
                task := asyncio.create_task(
                    put_horas_anteriores(
                        trip_id=trip.id,
                        payload=payload,
                        session=b,
                        active_org='11gt',
                        user=user,
                    )
                )
            )
            try:
                assert await aguardar_lock(
                    observer, task, pid=waiter, bloqueador=holder
                )
            finally:
                await a.commit()
            with pytest.raises(HTTPException) as erro:
                await task
        finally:
            await encerrar(tasks)
    assert erro.value.status_code == HTTPStatus.CONFLICT
    assert erro.value.detail == (
        'Cadastro alterado por outra gravação; recarregue'
    )

    async with AsyncSession(engine) as check:
        cab = await check.get(HorasAntCadastro, user.id)
        assert (cab.data_cadastro, cab.obs) == (date(2026, 2, 1), 'de A')
        assert await logs_da_pessoa(check, user.id) == []
        linhas = await check.scalars(
            select(HorasAntLinha).where(HorasAntLinha.user_id == user.id)
        )
        assert list(linhas) == []
