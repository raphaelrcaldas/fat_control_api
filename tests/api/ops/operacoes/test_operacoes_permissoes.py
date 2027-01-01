"""Cada ação da operação exige a própria permissão, e a referência do REDOP."""

import json
from datetime import date
from http import HTTPStatus

import pytest
from sqlalchemy import select

from fcontrol_api.models.security.logs import UserActionLog
from fcontrol_api.models.shared.operacao import OperacaoPessoal
from tests.factories import OperacaoFactory

pytestmark = pytest.mark.anyio

OP = 'ops.operacoes'
MILITAR = 'ops.operacoes.militar'
PERIODO = {
    'func': 'Apoio',
    'sit': 'd',
    'data_ingresso': '2025-06-02',
    'data_regresso': '2025-06-03',
}


def _auth(token):
    return {'Authorization': f'Bearer {token}'}


@pytest.fixture
async def url(session, users):
    user, _ = users
    op = OperacaoFactory(
        created_by=user.id,
        data_inicio=date(2025, 6, 1),
        data_fim=date(2025, 6, 10),
    )
    session.add(op)
    await session.commit()
    return f'/ops/operacoes/{op.id}'


@pytest.mark.parametrize(
    ('caminho', 'permissao'),
    [
        ('', (OP, 'view')),
        ('/etapas', (OP, 'view')),
        ('/candidatas', ('ops.operacoes.etapas', 'create')),
        ('/pessoal', (MILITAR, 'view')),
        ('/redop?data=2025-06-02', ('ops.operacoes.redop', 'view')),
    ],
)
async def test_leitura_exige_a_propria_permissao(
    client, url, make_perm_token, caminho, permissao
):
    todas = {
        (OP, 'view'),
        (OP, 'create'),
        (OP, 'update'),
        ('ops.operacoes.etapas', 'create'),
        (MILITAR, 'view'),
        (MILITAR, 'create'),
        ('ops.operacoes.sebo', 'view'),
        ('ops.operacoes.redop', 'view'),
    }
    sem = await make_perm_token(sorted(todas - {permissao}))
    resp = await client.get(f'{url}{caminho}', headers=_auth(sem))
    assert resp.status_code == HTTPStatus.FORBIDDEN


@pytest.mark.parametrize(
    ('caminho', 'permissao'),
    [
        ('/candidatas', ('ops.operacoes.etapas', 'create')),
        ('/pessoal', (MILITAR, 'view')),
        ('/redop?data=2025-06-02', ('ops.operacoes.redop', 'view')),
    ],
)
async def test_leitura_basta_a_propria_permissao(
    client, url, make_perm_token, caminho, permissao
):
    com = await make_perm_token([permissao])
    resp = await client.get(f'{url}{caminho}', headers=_auth(com))
    assert resp.status_code == HTTPStatus.OK


@pytest.mark.parametrize('pode', [True, False])
async def test_sebo_vem_nulo_sem_a_permissao(
    client, url, make_perm_token, pode
):
    perms = [(OP, 'view')] + [('ops.operacoes.sebo', 'view')] * pode
    resp = await client.get(url, headers=_auth(await make_perm_token(perms)))

    assert resp.status_code == HTTPStatus.OK
    dados = resp.json()['data']
    esperado = [] if pode else None
    assert (dados['sebo'], dados['sebo_funcoes']) == (esperado, esperado)


@pytest.mark.parametrize(
    ('acao', 'status'),
    [('create', HTTPStatus.FORBIDDEN), ('update', HTTPStatus.OK)],
)
async def test_editar_operacao_exige_update(
    client, url, make_perm_token, acao, status
):
    auth = _auth(await make_perm_token([(OP, acao)]))
    resp = await client.put(url, json={'obs': 'nova'}, headers=auth)
    assert resp.status_code == status


@pytest.mark.parametrize(
    ('acao', 'status'),
    [('create', HTTPStatus.FORBIDDEN), ('update', HTTPStatus.OK)],
)
async def test_editar_periodo_exige_update(
    client, url, users, session, make_perm_token, acao, status
):
    _, outro = users
    periodo = OperacaoPessoal(
        operacao_id=int(url.rsplit('/', 1)[1]),
        user_id=outro.id,
        func='Apoio',
        sit='d',
        data_ingresso=date(2025, 6, 2),
        data_regresso=date(2025, 6, 3),
    )
    session.add(periodo)
    await session.commit()

    auth = _auth(await make_perm_token([(MILITAR, acao)]))
    resp = await client.put(
        f'{url}/pessoal/{periodo.id}',
        json={'user_id': outro.id, **PERIODO},
        headers=auth,
    )
    assert resp.status_code == status


async def _detalhe(client, url, token):
    resp = await client.get(url, headers=_auth(token))
    return resp.json()['data']


async def test_hora_do_redop_e_valor_das_diarias_ficam_gravados(
    client, url, session, token
):
    dados = await _detalhe(client, url, token)
    assert (dados['redop_referencia'], dados['valor_diarias']) == (None, None)

    for corpo in (
        {'redop_referencia': '12:00'},
        {'valor_diarias': 15000.5},
        # Editar o resto da operação não mexe neles.
        {'obs': 'outra'},
    ):
        resp = await client.put(url, json=corpo, headers=_auth(token))
        assert resp.status_code == HTTPStatus.OK

    dados = await _detalhe(client, url, token)
    assert dados['redop_referencia'] == '12:00:00'
    assert dados['valor_diarias'] == 15000.5
    registros = (
        await session.scalars(select(UserActionLog.after).order_by('id'))
    ).all()
    assert json.loads(registros[1]) == {'valor_diarias': '15000.5'}

    # Campo esvaziado volta a "não informado".
    await client.put(url, json={'valor_diarias': None}, headers=_auth(token))
    assert (await _detalhe(client, url, token))['valor_diarias'] is None


async def test_criar_ja_com_o_valor_das_diarias(client, url, token):
    molde = await _detalhe(client, url, token)
    resp = await client.post(
        '/ops/operacoes/',
        json={
            'nome': 'COM VALOR',
            'tipo': 'operacao',
            'cidade_id': molde['cidade']['codigo'],
            'data_inicio': '2025-06-01',
            'data_fim': '2025-06-10',
            'valor_diarias': 0,
        },
        headers=_auth(token),
    )
    assert resp.status_code == HTTPStatus.CREATED
    nova = f'/ops/operacoes/{resp.json()["data"]["id"]}'
    assert (await _detalhe(client, nova, token))['valor_diarias'] == 0


@pytest.mark.parametrize(
    'corpo',
    [
        {'redop_referencia': '12:00:00Z'},
        {'redop_referencia': '25:00'},
        {'valor_diarias': -1},
        {'valor_diarias': 10.123},
        {'valor_diarias': 1e12},
    ],
)
async def test_hora_ou_valor_invalido_422(client, url, token, corpo):
    resp = await client.put(url, json=corpo, headers=_auth(token))
    assert resp.status_code == HTTPStatus.UNPROCESSABLE_ENTITY
