"""Meia diária obrigatória em missão de uma data com participantes `c/d`.

Decisão de domínio de 2026-10-03 (ver docs/ai/notes/dominio.md). A regra é
de escrita: valida cadastro, edição e simulação; leitura e recálculo de
históricos continuam livres.
"""

from copy import deepcopy
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from http import HTTPStatus

import pytest
from sqlalchemy import func, select

from fcontrol_api.models.cegep.missoes import FragMis, PernoiteFrag, UserFrag
from fcontrol_api.models.security.logs import UserActionLog
from fcontrol_api.services.custos.formato import chave_combinacao

pytestmark = pytest.mark.anyio

ROTA = '/cegep/missoes/'
ROTA_SIM = '/cegep/missoes/simular'
MSG_MEIA = 'marque a meia diária no pernoite'
MSG_SEM_PERNOITE = 'A missão precisa de ao menos um pernoite'


def headers(token):
    return {'Authorization': f'Bearer {token}'}


def _um_dia(payload: dict, dia: date, *, meia: bool, n_doc: int) -> dict:
    body = deepcopy(payload)
    body['n_doc'] = n_doc
    body['afast'] = datetime.combine(dia, time(8)).isoformat()
    body['regres'] = datetime.combine(dia, time(18)).isoformat()
    body['pernoites'][0]['data_ini'] = dia.isoformat()
    body['pernoites'][0]['data_fim'] = dia.isoformat()
    body['pernoites'][0]['meia_diaria'] = meia
    return body


def _com_sits(body: dict, users, sits: list[str]) -> dict:
    """Um participante por situação, a partir do militar do payload base."""
    modelo = body['users'][0]
    body['users'] = []
    for user, sit in zip(users, sits, strict=False):
        item = deepcopy(modelo)
        item.update(user_id=user.id, p_g=user.p_g, sit=sit)
        item['user'].update(
            id=user.id,
            p_g=user.p_g,
            nome_guerra=user.nome_guerra,
            nome_completo=user.nome_completo,
            id_fab=user.id_fab,
            saram=user.saram,
        )
        body['users'].append(item)
    return body


async def _missao(session, n_doc: int) -> FragMis | None:
    session.expire_all()
    return await session.scalar(
        select(FragMis).where(FragMis.n_doc == str(n_doc))
    )


def _totais(missao: FragMis, p_g: str, sit: str) -> tuple:
    bloco = missao.custos['totais'][chave_combinacao(p_g, sit)]
    return (
        bloco['dias'],
        Decimal(str(bloco['diarias'])),
        Decimal(str(bloco['total'])),
    )


@pytest.mark.parametrize('sit', ['c', 'd'])
async def test_mesmo_dia_sem_meia_diaria_e_rejeitado(
    client, session, token, missao_payload_comiss, sit
):
    dia = date.today() + timedelta(days=5)
    body = _um_dia(missao_payload_comiss, dia, meia=False, n_doc=7101)
    body['users'][0]['sit'] = sit

    response = await client.post(ROTA, json=body, headers=headers(token))

    assert response.status_code == HTTPStatus.BAD_REQUEST
    assert MSG_MEIA in response.json()['message']
    assert await _missao(session, 7101) is None


@pytest.mark.parametrize('sit', ['c', 'd'])
async def test_mesmo_dia_com_meia_diaria_conta_um_dia_e_meia_diaria(
    client, session, token, missao_payload_comiss, sit
):
    dia = date.today() + timedelta(days=5)
    body = _um_dia(missao_payload_comiss, dia, meia=True, n_doc=7102)
    body['users'][0]['sit'] = sit
    p_g = body['users'][0]['p_g']

    response = await client.post(ROTA, json=body, headers=headers(token))

    assert response.status_code == HTTPStatus.OK, response.text
    dias, diarias, valor = _totais(await _missao(session, 7102), p_g, sit)
    assert (dias, diarias) == (1, Decimal('0.5'))
    assert valor > 0


async def test_somente_g_dispensa_e_meia_diaria_nao_altera_gratificacao(
    client, session, token, missao_base_payload
):
    dia = date.today() + timedelta(days=40)
    p_g = missao_base_payload['users'][0]['p_g']
    resultados = []
    for n_doc, meia in ((7103, False), (7104, True)):
        body = _um_dia(missao_base_payload, dia, meia=meia, n_doc=n_doc)
        body['users'][0]['sit'] = 'g'
        response = await client.post(ROTA, json=body, headers=headers(token))
        assert response.status_code == HTTPStatus.OK, response.text
        resultados.append(_totais(await _missao(session, n_doc), p_g, 'g'))
        # Mesma data para o mesmo militar: a segunda colidiria com a
        # primeira. Remove pelo próprio endpoint antes de repetir.
        missao = await _missao(session, n_doc)
        response = await client.delete(
            f'{ROTA}{missao.id}', headers=headers(token)
        )
        assert response.status_code == HTTPStatus.OK, response.text

    assert resultados[0] == resultados[1]
    assert resultados[0][:2] == (1, 0)


async def test_missao_mista_exige_meia_diaria_e_preserva_gratificacao(
    client, session, token, missao_base_payload, users
):
    dia = date.today() + timedelta(days=40)
    base = _com_sits(deepcopy(missao_base_payload), users, ['d', 'g'])
    pg_d, pg_g = (u['p_g'] for u in base['users'])

    sem = _um_dia(base, dia, meia=False, n_doc=7105)
    response = await client.post(ROTA, json=sem, headers=headers(token))
    assert response.status_code == HTTPStatus.BAD_REQUEST
    assert MSG_MEIA in response.json()['message']

    com = _um_dia(base, dia, meia=True, n_doc=7105)
    response = await client.post(ROTA, json=com, headers=headers(token))
    assert response.status_code == HTTPStatus.OK, response.text
    missao = await _missao(session, 7105)
    assert _totais(missao, pg_d, 'd')[:2] == (1, Decimal('0.5'))
    assert _totais(missao, pg_g, 'g')[:2] == (1, 0)


@pytest.mark.parametrize('campo', ['missao', 'pernoite'])
async def test_acrescimo_de_deslocamento_nao_dispensa_meia_diaria(
    client, token, missao_base_payload, campo
):
    body = _um_dia(
        missao_base_payload,
        date.today() + timedelta(days=40),
        meia=False,
        n_doc=7106,
    )
    if campo == 'missao':
        body['acrec_desloc'] = True
    else:
        body['pernoites'][0]['acrec_desloc'] = True

    response = await client.post(ROTA, json=body, headers=headers(token))

    assert response.status_code == HTTPStatus.BAD_REQUEST
    assert MSG_MEIA in response.json()['message']


async def test_mesmo_dia_sem_pernoite_e_rejeitado(
    client, session, token, missao_base_payload
):
    body = _um_dia(
        missao_base_payload,
        date.today() + timedelta(days=40),
        meia=True,
        n_doc=7107,
    )
    body['pernoites'] = []

    response = await client.post(ROTA, json=body, headers=headers(token))

    assert response.status_code == HTTPStatus.BAD_REQUEST
    assert MSG_SEM_PERNOITE in response.json()['message']
    assert await _missao(session, 7107) is None


async def test_atravessar_meia_noite_nao_e_missao_de_uma_data(
    client, token, missao_base_payload
):
    dia = date.today() + timedelta(days=40)
    body = deepcopy(missao_base_payload)
    body['n_doc'] = 7108
    body['afast'] = datetime.combine(dia, time(20)).isoformat()
    body['regres'] = datetime.combine(
        dia + timedelta(days=1), time(6)
    ).isoformat()
    body['pernoites'][0].update(
        data_ini=dia.isoformat(),
        data_fim=(dia + timedelta(days=1)).isoformat(),
        meia_diaria=False,
    )

    response = await client.post(ROTA, json=body, headers=headers(token))

    assert response.status_code == HTTPStatus.OK, response.text


async def test_trecho_de_um_dia_em_missao_de_varias_datas_nao_exige(
    client, token, missao_base_payload
):
    dia = date.today() + timedelta(days=40)
    body = deepcopy(missao_base_payload)
    body['n_doc'] = 7109
    # Internacional: em missão nacional, trecho sem noite só vale como o
    # último com meia diária (regra de encadeamento), então este cenário —
    # trecho de um dia sem meia — só existe em missão internacional.
    body['internacional'] = True
    body['afast'] = datetime.combine(dia, time(8)).isoformat()
    body['regres'] = datetime.combine(
        dia + timedelta(days=2), time(18)
    ).isoformat()
    primeiro = body['pernoites'][0]
    primeiro.update(
        data_ini=dia.isoformat(),
        data_fim=(dia + timedelta(days=2)).isoformat(),
        meia_diaria=False,
    )
    ultimo = deepcopy(primeiro)
    ultimo.update(
        data_ini=(dia + timedelta(days=2)).isoformat(),
        data_fim=(dia + timedelta(days=2)).isoformat(),
    )
    body['pernoites'].append(ultimo)

    response = await client.post(ROTA, json=body, headers=headers(token))

    assert response.status_code == HTTPStatus.OK, response.text


async def test_edicao_rejeitada_preserva_missao_custos_e_logs(
    client, session, token, missao_base_payload
):
    dia = date.today() + timedelta(days=40)
    body = _um_dia(missao_base_payload, dia, meia=True, n_doc=7110)
    response = await client.post(ROTA, json=body, headers=headers(token))
    assert response.status_code == HTTPStatus.OK, response.text
    missao = await _missao(session, 7110)
    custos_antes = deepcopy(missao.custos)
    pernoites_antes = await session.scalar(
        select(func.count()).where(PernoiteFrag.frag_id == missao.id)
    )
    users_antes = list(
        await session.scalars(
            select(UserFrag.sit).where(UserFrag.frag_id == missao.id)
        )
    )
    logs_antes = await session.scalar(
        select(func.count()).where(
            UserActionLog.resource == 'missao',
            UserActionLog.resource_id == missao.id,
        )
    )

    # Edição de outro campo, mas sem meia diária: rejeitada por inteiro.
    edicao = deepcopy(body)
    edicao['id'] = missao.id
    edicao['desc'] = 'Alterada'
    edicao['pernoites'][0]['meia_diaria'] = False
    response = await client.post(ROTA, json=edicao, headers=headers(token))

    assert response.status_code == HTTPStatus.BAD_REQUEST
    assert MSG_MEIA in response.json()['message']
    depois = await _missao(session, 7110)
    assert depois.desc == body['desc']
    assert depois.custos == custos_antes
    pernoite = await session.scalar(
        select(PernoiteFrag).where(PernoiteFrag.frag_id == missao.id)
    )
    assert pernoite.meia_diaria is True
    assert (
        await session.scalar(
            select(func.count()).where(PernoiteFrag.frag_id == missao.id)
        )
        == pernoites_antes
    )
    assert (
        list(
            await session.scalars(
                select(UserFrag.sit).where(UserFrag.frag_id == missao.id)
            )
        )
        == users_antes
    )
    assert (
        await session.scalar(
            select(func.count()).where(
                UserActionLog.resource == 'missao',
                UserActionLog.resource_id == missao.id,
            )
        )
        == logs_antes
    )


async def test_edicao_para_uma_data_exige_meia_diaria(
    client, session, token, missao_base_payload
):
    """Histórico de várias datas encurtado para uma: a regra vale na edição."""
    response = await client.post(
        ROTA,
        json={**missao_base_payload, 'n_doc': 7111},
        headers=headers(token),
    )
    assert response.status_code == HTTPStatus.OK, response.text
    missao = await _missao(session, 7111)
    regres_antes = missao.regres

    dia = date.today() + timedelta(days=30)
    edicao = _um_dia(missao_base_payload, dia, meia=False, n_doc=7111)
    edicao['id'] = missao.id
    response = await client.post(ROTA, json=edicao, headers=headers(token))
    assert response.status_code == HTTPStatus.BAD_REQUEST
    assert MSG_MEIA in response.json()['message']
    assert (await _missao(session, 7111)).regres == regres_antes

    edicao['pernoites'][0]['meia_diaria'] = True
    response = await client.post(ROTA, json=edicao, headers=headers(token))
    assert response.status_code == HTTPStatus.OK, response.text


# ============ Simulador (sem afast/regres: envelope dos pernoites) ===========

DIA_SIM = date(2026, 3, 10)


def _sim(pernoites, combinacoes):
    return {
        'acrec_desloc': False,
        'pernoites': [
            {
                'data_ini': ini.isoformat(),
                'data_fim': fim.isoformat(),
                'cidade_id': 3550308,
                'meia_diaria': meia,
                'acrec_desloc': False,
            }
            for ini, fim, meia in pernoites
        ],
        'combinacoes': [
            {'p_g': 'cp', 'sit': sit, 'qtd': 1} for sit in combinacoes
        ],
    }


@pytest.mark.parametrize('sits', [['c'], ['d'], ['c', 'g'], ['d', 'g']])
async def test_simulador_uma_data_com_diaria_exige_meia(client, token, sits):
    sem = _sim([(DIA_SIM, DIA_SIM, False)], sits)
    response = await client.post(ROTA_SIM, json=sem, headers=headers(token))
    assert response.status_code == HTTPStatus.BAD_REQUEST
    assert MSG_MEIA in response.json()['message']

    com = _sim([(DIA_SIM, DIA_SIM, True)], sits)
    response = await client.post(ROTA_SIM, json=com, headers=headers(token))
    assert response.status_code == HTTPStatus.OK, response.text


async def test_simulador_somente_g_dispensa_e_mantem_valor(client, token):
    valores = []
    for meia in (False, True):
        response = await client.post(
            ROTA_SIM,
            json=_sim([(DIA_SIM, DIA_SIM, meia)], ['g']),
            headers=headers(token),
        )
        assert response.status_code == HTTPStatus.OK, response.text
        data = response.json()['data']
        valores.append((data['total_geral'], data['total_dias']))
    assert valores[0] == valores[1]


async def test_simulador_trecho_de_um_dia_em_varias_datas_nao_exige(
    client, token
):
    fim = DIA_SIM + timedelta(days=2)
    payload = _sim(
        [(DIA_SIM, fim, False), (fim, fim, False)],
        ['d'],
    )
    response = await client.post(
        ROTA_SIM, json=payload, headers=headers(token)
    )
    assert response.status_code == HTTPStatus.OK, response.text


async def test_simulador_data_invertida_nao_aplica_a_regra(client, token):
    """Pernoite inválido já recusa; a regra não calcula envelope sobre ele."""
    payload = _sim(
        [(DIA_SIM, DIA_SIM, False), (DIA_SIM, DIA_SIM - timedelta(1), False)],
        ['d'],
    )
    response = await client.post(
        ROTA_SIM, json=payload, headers=headers(token)
    )
    assert response.status_code == HTTPStatus.BAD_REQUEST
    assert MSG_MEIA not in response.json()['message']


async def test_simulador_duplicata_continua_detectada(client, token):
    payload = _sim(
        [(DIA_SIM, DIA_SIM, True), (DIA_SIM, DIA_SIM, True)],
        ['d'],
    )
    response = await client.post(
        ROTA_SIM, json=payload, headers=headers(token)
    )
    assert response.status_code == HTTPStatus.BAD_REQUEST
    assert 'duplicados ou com datas sobrepostas' in response.json()['message']
