"""Pendências do militar na consulta da missão: o que a gravação recusaria."""

from datetime import date, datetime
from http import HTTPStatus

import pytest

from tests.factories import (
    ComissFactory,
    FragMisFactory,
    PernoiteFragFactory,
    UserFragFactory,
)

pytestmark = pytest.mark.anyio

URL = '/cegep/missoes/'


@pytest.fixture
def lancar(session, users):
    """Missão já gravada com o militar, do dia `ini` ao `fim` de 03/2026."""

    async def _lancar(ini, fim, *, meia=False, uae='11gt'):
        missao = FragMisFactory(
            tipo_doc='om',
            n_doc='112',
            afast=datetime(2026, 3, ini, 8),
            regres=datetime(2026, 3, fim, 18),
            uae=uae,
        )
        session.add(missao)
        await session.flush()
        session.add_all([
            PernoiteFragFactory(
                frag_id=missao.id,
                cidade_id=3550308,
                data_ini=date(2026, 3, ini),
                data_fim=date(2026, 3, fim),
                meia_diaria=meia,
            ),
            UserFragFactory(
                frag_id=missao.id,
                user_id=users[0].id,
                sit='d',
                p_g=users[0].p_g,
            ),
        ])
        await session.commit()
        return missao

    return _lancar


@pytest.fixture
def consultar(client, token, users):
    async def _consultar(ini, fim, *, sit='d', **extra):
        r = await client.post(
            f'{URL}postos',
            headers={'Authorization': f'Bearer {token}'},
            json={
                'afast': f'2026-03-{ini}T08:00:00',
                'regres': f'2026-03-{fim}T18:00:00',
                'militares': [{'user_id': users[0].id, 'sit': sit}],
                **extra,
            },
        )
        assert r.status_code == HTTPStatus.OK, r.text
        return r.json()['data'][0]

    return _consultar


@pytest.fixture
def salvar(client, token, missao_base_payload):
    async def _salvar(ini, fim, *, sit='d', meia=False, **extra):
        p = missao_base_payload
        return await client.post(
            URL,
            headers={'Authorization': f'Bearer {token}'},
            json={
                **p,
                'afast': f'2026-03-{ini}T08:00:00',
                'regres': f'2026-03-{fim}T18:00:00',
                'pernoites': [
                    {
                        **p['pernoites'][0],
                        'data_ini': f'2026-03-{ini}',
                        'data_fim': f'2026-03-{fim}',
                        'meia_diaria': meia,
                    }
                ],
                'users': [{**p['users'][0], 'sit': sit}],
                **extra,
            },
        )

    return _salvar


async def test_sobreposicao_traz_a_missao_para_abrir(
    lancar, consultar, salvar
):
    missao = await lancar(12, 15)
    militar = await consultar(10, 20)
    assert militar['bloqueia'] is True
    assert militar['aviso'] is None
    assert militar['pendencias'] == [
        {
            'texto': (
                'Já está na OM 112, de 12/03/2026 a 15/03/2026: '
                'sobreposição de datas.'
            ),
            'missao_id': missao.id,
            'comiss_id': None,
        }
    ]
    assert (await salvar(10, 20)).status_code == HTTPStatus.BAD_REQUEST


async def test_uma_pendencia_por_missao(lancar, consultar):
    primeira = await lancar(11, 12)
    segunda = await lancar(14, 15)
    militar = await consultar(10, 20)
    assert [p['missao_id'] for p in militar['pendencias']] == [
        primeira.id,
        segunda.id,
    ]


async def test_a_propria_missao_em_edicao_nao_conflita(lancar, consultar):
    missao = await lancar(12, 15)
    militar = await consultar(12, 16, missao_id=missao.id)
    assert (militar['pendencias'], militar['bloqueia']) == ([], False)


async def test_missao_de_outra_org_so_identifica_a_sigla(lancar, consultar):
    # Duas na mesma unidade: a frase seria igual, e sai uma vez só.
    await lancar(12, 13, uae='1gt')
    await lancar(14, 15, uae='1gt')
    [pendencia] = (await consultar(10, 20))['pendencias']
    assert pendencia == {
        'texto': 'Já está em missão da 1GT: sobreposição de datas.',
        'missao_id': None,
        'comiss_id': None,
    }


@pytest.mark.parametrize('meia', [True, False])
async def test_meia_diaria_no_dia_do_afastamento(
    lancar, consultar, salvar, meia
):
    """A outra termina no dia 10, às 18h; esta começa no dia 10, às 20h."""
    await lancar(5, 10, meia=meia)
    militar = await consultar(10, 15, afast='2026-03-10T20:00:00')
    assert bool(militar['pendencias']) is meia
    if meia:
        assert 'conflito com meia diária' in militar['pendencias'][0]['texto']
    r = await salvar(10, 15, afast='2026-03-10T20:00:00')
    assert (r.status_code == HTTPStatus.BAD_REQUEST) is meia, r.text


@pytest.mark.parametrize('meia', [True, False])
async def test_meia_diaria_no_regresso(lancar, consultar, salvar, meia):
    await lancar(15, 18)
    militar = await consultar(
        10, 15, regres='2026-03-15T07:00:00', meia_diaria_regresso=meia
    )
    assert bool(militar['pendencias']) is meia
    r = await salvar(10, 15, meia=meia, regres='2026-03-15T07:00:00')
    assert (r.status_code == HTTPStatus.BAD_REQUEST) is meia, r.text


@pytest.mark.parametrize(
    ('status', 'fim', 'trecho'),
    [
        (None, None, 'Não está comissionado'),
        ('aberto', 12, 'Não tem comissionamento que cubra'),
        ('fechado', 31, 'está fechado'),
        ('aberto', 31, None),
    ],
)
async def test_comissionamento(
    session, users, consultar, salvar, status, fim, trecho
):
    comiss = None
    if status:
        comiss = ComissFactory(
            user_id=users[0].id,
            data_ab=date(2026, 3, 1),
            data_fc=date(2026, 3, fim),
            status=status,
        )
        session.add(comiss)
        await session.commit()

    # Só vale para a situação `c`.
    assert (await consultar(10, 15))['pendencias'] == []

    militar = await consultar(10, 15, sit='c')
    if trecho is None:
        assert (militar['pendencias'], militar['bloqueia']) == ([], False)
        return
    [pendencia] = militar['pendencias']
    assert trecho in pendencia['texto']
    assert pendencia['comiss_id'] == (
        comiss.id if status == 'fechado' else None
    )
    assert militar['bloqueia'] is True
    r = await salvar(10, 15, sit='c')
    assert r.status_code == HTTPStatus.BAD_REQUEST


async def test_militar_de_outra_org_nao_revela_missoes(
    session, users, lancar, consultar
):
    await lancar(12, 15)
    users[0].unidade = '1gt'
    await session.commit()
    militar = await consultar(10, 20, sit='c')
    assert militar['pendencias'] == []
    assert militar['aviso'] == 'Militar não encontrado nesta unidade.'


async def test_horario_com_fuso_recusado(client, token, users):
    r = await client.post(
        f'{URL}postos',
        headers={'Authorization': f'Bearer {token}'},
        json={
            'afast': '2026-03-10T08:00:00Z',
            'regres': '2026-03-15T18:00:00Z',
            'militares': [{'user_id': users[0].id}],
        },
    )
    assert r.status_code == HTTPStatus.UNPROCESSABLE_ENTITY
