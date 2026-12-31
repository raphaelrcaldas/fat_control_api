"""Posto do militar na missão, vindo do histórico de promoções."""

from datetime import date
from http import HTTPStatus

import pytest
from sqlalchemy import delete, select

from fcontrol_api.models.cegep.missoes import FragMis, UserFrag
from fcontrol_api.models.shared.users import UserPromo
from tests.factories import ComissFactory, UserPromoFactory

pytestmark = pytest.mark.anyio

URL = '/cegep/missoes/'
PROMOCAO = date(2026, 8, 31)


def auth(token):
    return {'Authorization': f'Bearer {token}'}


@pytest.fixture
async def capitao(session, users):
    """CP desde 2019, promovido a MJ em 31/08/2026."""
    user, _ = users
    user.p_g = 'mj'
    await session.execute(
        delete(UserPromo).where(UserPromo.user_id == user.id)
    )
    session.add_all([
        UserPromoFactory(
            user_id=user.id, p_g='cp', data_promo=date(2019, 12, 25)
        ),
        UserPromoFactory(user_id=user.id, p_g='mj', data_promo=PROMOCAO),
    ])
    await session.commit()
    await session.refresh(user)
    return user


@pytest.fixture
def salvar(client, token, missao_base_payload):
    async def _salvar(ini, fim, *, sit='d', meia=False, **extra):
        p = missao_base_payload
        pernoite = {
            **p['pernoites'][0],
            'data_ini': ini,
            'data_fim': fim,
            'meia_diaria': meia,
        }
        payload = {
            **p,
            'afast': f'{ini}T08:00:00',
            'regres': f'{fim}T18:00:00',
            'pernoites': [pernoite],
            'users': [{**p['users'][0], 'sit': sit}],
            **extra,
        }
        return await client.post(URL, headers=auth(token), json=payload)

    return _salvar


@pytest.fixture
def consultar(client, token):
    async def _consultar(user_id, ini, fim, *, sit='d', **extra):
        r = await client.post(
            f'{URL}postos',
            headers=auth(token),
            json={
                'afast': f'{ini}T08:00:00',
                'regres': f'{fim}T18:00:00',
                'militares': [{'user_id': user_id, 'sit': sit}],
                **extra,
            },
        )
        assert r.status_code == HTTPStatus.OK, r.text
        return r.json()['data'][0]

    return _consultar


async def _gravados(session):
    linhas = await session.execute(
        select(FragMis.afast, UserFrag.p_g, FragMis.custos)
        .join(UserFrag, UserFrag.frag_id == FragMis.id)
        .order_by(FragMis.afast)
    )
    return linhas.all()


async def test_divisao_na_data_da_promocao(session, capitao, salvar):
    """30→31/08 paga uma diária de CP; 31/08→05/09, cinco de MJ."""
    primeira = await salvar('2026-08-30', '2026-08-31')
    assert primeira.status_code == HTTPStatus.OK, primeira.text
    segunda = await salvar(
        '2026-08-31', '2026-09-05', afast='2026-08-31T18:00:00'
    )
    assert segunda.status_code == HTTPStatus.OK, segunda.text

    cp, mj = await _gravados(session)
    assert (cp.p_g, mj.p_g) == ('cp', 'mj')
    assert cp.custos['totais']['cp|d']['diarias'] == '1.0'
    assert mj.custos['totais']['mj|d']['diarias'] == '5.0'


async def test_promocao_durante_a_missao_recusada(session, capitao, salvar):
    r = await salvar('2026-08-30', '2026-09-05')
    assert r.status_code == HTTPStatus.BAD_REQUEST
    msg = r.json()['message']
    assert capitao.nome_guerra.upper() in msg
    assert 'há promoção a MJ em 31/08/2026' in msg
    assert (
        'de 30/08/2026 a 31/08/2026, sem meia diária, como CP; '
        'e a partir de 31/08/2026, como MJ'
    ) in msg
    assert await _gravados(session) == []


@pytest.mark.parametrize(
    ('sit', 'meia', 'bloqueia'),
    [
        ('c', False, False),
        ('d', False, False),
        (None, False, False),
        ('d', True, True),
        ('g', False, True),
    ],
)
async def test_promocao_no_dia_do_regresso(
    session, capitao, consultar, sit, meia, bloqueia
):
    """Só impede quando a data do regresso é paga."""
    session.add(
        ComissFactory(
            user_id=capitao.id,
            data_ab=date(2026, 8, 1),
            data_fc=date(2026, 9, 30),
        )
    )
    await session.commit()
    posto = await consultar(
        capitao.id,
        '2026-08-28',
        '2026-08-31',
        sit=sit,
        meia_diaria_regresso=meia,
    )
    assert posto['p_g'] == 'cp'
    assert posto['bloqueia'] is bloqueia


async def test_grat_rep_termina_na_vespera(capitao, consultar):
    posto = await consultar(capitao.id, '2026-08-29', '2026-09-05', sit='g')
    assert 'de 29/08/2026 a 30/08/2026, como CP' in posto['aviso']


async def test_promocao_na_data_do_afastamento(capitao, consultar):
    posto = await consultar(capitao.id, '2026-08-31', '2026-09-05')
    assert posto == {
        'user_id': capitao.id,
        'p_g': 'mj',
        'aviso': None,
        'pendencias': [],
        'bloqueia': False,
        'atualizar_historico': False,
    }


async def test_ultima_promocao_diferente_do_cadastro_avisa(
    session, capitao, consultar
):
    """Falta a promoção mais recente no histórico: pede para atualizar."""
    capitao.p_g = 'tc'
    await session.commit()
    posto = await consultar(capitao.id, '2026-09-10', '2026-09-15')
    assert (posto['p_g'], posto['bloqueia']) == ('mj', False)
    assert posto['atualizar_historico'] is True
    assert (
        'última promoção do histórico (MJ) é diferente do posto atual do '
        'cadastro (TC)'
    ) in posto['aviso']
    assert posto['aviso'].count('Atualize o histórico') == 1


async def test_missao_nova_sem_historico_recusada(session, capitao, salvar):
    r = await salvar('2018-03-01', '2018-03-05')
    assert r.status_code == HTTPStatus.BAD_REQUEST
    assert (
        'não há promoção registrada no histórico até 01/03/2018'
        in r.json()['message']
    )
    assert await _gravados(session) == []


async def test_edicao_sem_historico_mantem_o_gravado(
    session, users, missao_existente, salvar, consultar
):
    user, _ = users
    await session.execute(delete(UserPromo))
    await session.commit()

    periodo = (
        missao_existente.afast.date().isoformat(),
        missao_existente.regres.date().isoformat(),
    )
    posto = await consultar(user.id, *periodo, missao_id=missao_existente.id)
    assert (posto['p_g'], posto['bloqueia']) == (user.p_g, False)
    assert 'Mantido o já gravado' in posto['aviso']
    assert posto['atualizar_historico'] is True

    # O posto enviado pelo cliente não entra no lugar do gravado.
    r = await salvar(*periodo, id=missao_existente.id)
    assert r.status_code == HTTPStatus.OK, r.text
    assert [linha.p_g for linha in await _gravados(session)] == [user.p_g]


async def test_edicao_com_promocao_no_meio_e_sem_posto_anterior(
    session, capitao, missao_existente, consultar
):
    """Gravado MJ, promovido a MJ no meio: falta o posto dos dias antes."""
    await session.execute(delete(UserPromo).where(UserPromo.p_g == 'cp'))
    await session.commit()
    posto = await consultar(
        capitao.id, '2026-08-30', '2026-09-05', missao_id=missao_existente.id
    )
    assert (posto['p_g'], posto['bloqueia']) == (None, True)
    assert posto['atualizar_historico'] is True


async def test_edicao_corrige_posto_divergente(
    session, capitao, missao_existente, salvar, consultar
):
    """A missão foi gravada com o posto da fixture; o histórico diz outro."""
    gravado = capitao.p_g
    periodo = ('2026-05-10', '2026-05-15')
    posto = await consultar(
        capitao.id, *periodo, missao_id=missao_existente.id
    )
    assert (posto['p_g'], posto['bloqueia']) == ('cp', False)
    assert f'gravada com {gravado.upper()}' in posto['aviso']
    assert posto['atualizar_historico'] is True

    r = await salvar(*periodo, id=missao_existente.id)
    assert r.status_code == HTTPStatus.OK, r.text
    assert [linha.p_g for linha in await _gravados(session)] == ['cp']


async def test_consulta_ignora_missao_de_outra_org(
    session, users, missao_existente, consultar
):
    """O posto gravado por outra unidade não é revelado."""
    user, _ = users
    await session.execute(delete(UserPromo))
    missao_existente.uae = '1gt'
    await session.commit()
    posto = await consultar(
        user.id, '2026-05-10', '2026-05-15', missao_id=missao_existente.id
    )
    assert posto['p_g'] is None
    assert posto['bloqueia'] is True


async def test_militar_de_outra_org_nao_revela_o_historico(
    session, capitao, salvar, consultar
):
    capitao.unidade = '1gt'
    await session.commit()

    posto = await consultar(capitao.id, '2026-08-30', '2026-09-05')
    assert posto == {
        'user_id': capitao.id,
        'p_g': None,
        'aviso': 'Militar não encontrado nesta unidade.',
        'pendencias': [],
        'bloqueia': True,
        'atualizar_historico': False,
    }

    r = await salvar('2026-08-30', '2026-09-05')
    assert r.status_code == HTTPStatus.BAD_REQUEST
    assert 'MJ' not in r.json()['message']
    assert '31/08' not in r.json()['message']
    assert await _gravados(session) == []


async def test_transferido_continua_na_missao_em_edicao(
    session, capitao, missao_existente, salvar
):
    capitao.unidade = '1gt'
    await session.commit()
    r = await salvar('2026-05-10', '2026-05-15', id=missao_existente.id)
    assert r.status_code == HTTPStatus.OK, r.text
    assert [linha.p_g for linha in await _gravados(session)] == ['cp']


async def test_consulta_exige_permissao(client, token_sem_perm):
    r = await client.post(
        f'{URL}postos',
        headers=auth(token_sem_perm),
        json={
            'afast': '2026-08-30T08:00:00',
            'regres': '2026-09-05T18:00:00',
            'militares': [{'user_id': 1}],
        },
    )
    assert r.status_code == HTTPStatus.FORBIDDEN
