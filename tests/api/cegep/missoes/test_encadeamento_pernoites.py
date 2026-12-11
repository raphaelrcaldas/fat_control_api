"""Encadeamento dos pernoites em missão nacional.

Decisão de domínio de 2026-12-11 (ver docs/ai/notes/dominio.md): em missão
não internacional, o 1º pernoite começa na data do afastamento, cada um
começa na data em que o anterior termina, a mesma cidade não se repete em
pernoites seguidos e o último termina na data do regresso. Só datas, sem
hora. Missão internacional fica dispensada. Regra de escrita: missões já
gravadas fora dela só são cobradas quando alguém as edita.
"""

from copy import deepcopy
from datetime import date, datetime, time, timedelta
from http import HTTPStatus

import pytest
from sqlalchemy import select

from fcontrol_api.models.cegep.missoes import FragMis

pytestmark = pytest.mark.anyio

ROTA = '/cegep/missoes/'
SP = {'codigo': 3550308, 'nome': 'Sao Paulo', 'uf': 'SP'}
RJ = {'codigo': 3304557, 'nome': 'Rio de Janeiro', 'uf': 'RJ'}
BSB = {'codigo': 5300108, 'nome': 'Brasilia', 'uf': 'DF'}


def headers(token):
    return {'Authorization': f'Bearer {token}'}


def _dia(n: int) -> date:
    return date.today() + timedelta(days=60 + n)


def _missao(
    payload: dict,
    n_doc: int,
    trechos: list[tuple[dict, int, int]],
    *,
    afast: int = 0,
    regres: int | None = None,
    meia_ultimo: bool = False,
) -> dict:
    """Missão do dia `afast` ao dia `regres` com os trechos (cidade, ini, fim).

    Dias contados a partir de `_dia(0)`; `regres` padrão é o fim do último
    trecho. Horas de afastamento e regresso fora da meia-noite, para provar
    que só a data conta.
    """
    body = deepcopy(payload)
    body['n_doc'] = n_doc
    fim = trechos[-1][2] if regres is None else regres
    body['afast'] = datetime.combine(_dia(afast), time(9)).isoformat()
    body['regres'] = datetime.combine(_dia(fim), time(1, 50)).isoformat()
    modelo = body['pernoites'][0]
    body['pernoites'] = [
        {
            **modelo,
            'cidade_id': cidade['codigo'],
            'cidade': cidade,
            'data_ini': _dia(ini).isoformat(),
            'data_fim': _dia(fim_trecho).isoformat(),
            'meia_diaria': meia_ultimo and i == len(trechos) - 1,
        }
        for i, (cidade, ini, fim_trecho) in enumerate(trechos)
    ]
    return body


async def _criar(client, token, body):
    return await client.post(ROTA, json=body, headers=headers(token))


async def test_encadeamento_valido_e_cidade_que_volta(
    client, token, missao_base_payload
):
    """SP 0→2, RJ 2→3, SP 3→3 (meia): a cidade pode voltar depois de outra."""
    body = _missao(
        missao_base_payload,
        8101,
        [(SP, 0, 2), (RJ, 2, 3), (SP, 3, 3)],
        meia_ultimo=True,
    )
    response = await _criar(client, token, body)
    assert response.status_code == HTTPStatus.OK, response.text


async def test_ordem_do_payload_nao_importa(
    client, token, missao_base_payload
):
    body = _missao(missao_base_payload, 8102, [(SP, 0, 2), (RJ, 2, 4)])
    body['pernoites'].reverse()
    response = await _criar(client, token, body)
    assert response.status_code == HTTPStatus.OK, response.text


# (n_doc, trechos, ajuste de afast/regres, trecho esperado na mensagem)
CASOS_RECUSADOS = {
    'inicio': (
        8111,
        [(SP, 1, 3)],
        {'afast': 0},
        'O primeiro pernoite (SAO PAULO-SP) deve começar na data do '
        'afastamento',
    ),
    'lacuna': (
        8112,
        [(SP, 0, 2), (RJ, 3, 5)],
        {},
        'Pernoite em RIO DE JANEIRO-RJ deve começar em',
    ),
    'cidade-repetida': (
        8113,
        [(SP, 0, 2), (SP, 2, 4)],
        {},
        'SAO PAULO-SP não pode se repetir em pernoites seguidos',
    ),
    'fim': (
        8114,
        [(SP, 0, 2), (RJ, 2, 4)],
        {'regres': 5},
        'O último pernoite (RIO DE JANEIRO-RJ) deve terminar na data do '
        'regresso',
    ),
}


@pytest.mark.parametrize(
    'caso', CASOS_RECUSADOS.values(), ids=CASOS_RECUSADOS.keys()
)
async def test_missao_nacional_fora_do_encadeamento_recusada(
    client, session, token, missao_base_payload, caso
):
    n_doc, trechos, extra, trecho_msg = caso
    body = _missao(missao_base_payload, n_doc, trechos, **extra)

    response = await _criar(client, token, body)

    assert response.status_code == HTTPStatus.BAD_REQUEST, response.text
    assert trecho_msg in response.json()['message']
    gravada = await session.scalar(
        select(FragMis).where(FragMis.n_doc == str(n_doc))
    )
    assert gravada is None


async def test_varios_erros_sao_acumulados(client, token, missao_base_payload):
    """Início, lacuna e fim errados de uma vez: as três mensagens voltam."""
    body = _missao(
        missao_base_payload,
        8121,
        [(SP, 1, 2), (RJ, 3, 4)],
        afast=0,
        regres=5,
    )
    response = await _criar(client, token, body)

    assert response.status_code == HTTPStatus.BAD_REQUEST, response.text
    msg = response.json()['message']
    assert 'deve começar na data do afastamento' in msg
    assert 'Pernoite em RIO DE JANEIRO-RJ deve começar em' in msg
    assert 'deve terminar na data do regresso' in msg


async def test_missao_internacional_dispensada(
    client, token, missao_base_payload
):
    """Mesmo layout recusado para nacional (início, lacuna, repetição, fim)."""
    body = _missao(
        missao_base_payload,
        8131,
        [(BSB, 1, 2), (BSB, 3, 4)],
        afast=0,
        regres=5,
    )
    body['internacional'] = True

    response = await _criar(client, token, body)

    assert response.status_code == HTTPStatus.OK, response.text


async def test_edicao_tambem_exige_encadeamento(
    client, session, token, missao_base_payload
):
    """Internacional gravada fora do encadeamento não vira nacional assim."""
    body = _missao(
        missao_base_payload, 8141, [(SP, 0, 2), (RJ, 3, 4)], regres=4
    )
    body['internacional'] = True
    response = await _criar(client, token, body)
    assert response.status_code == HTTPStatus.OK, response.text
    missao = await session.scalar(
        select(FragMis).where(FragMis.n_doc == '8141')
    )

    body['id'] = missao.id
    body['internacional'] = False
    response = await _criar(client, token, body)

    assert response.status_code == HTTPStatus.BAD_REQUEST, response.text
    assert (
        'Pernoite em RIO DE JANEIRO-RJ deve começar em'
        in (response.json()['message'])
    )


async def test_edicao_sem_o_campo_usa_o_valor_gravado(
    client, session, token, missao_base_payload
):
    """Cliente antigo não envia `internacional`: a missão continua
    internacional e não é cobrada pelo encadeamento de missão nacional."""
    body = _missao(
        missao_base_payload, 8151, [(SP, 0, 2), (RJ, 3, 4)], regres=4
    )
    body['internacional'] = True
    response = await _criar(client, token, body)
    assert response.status_code == HTTPStatus.OK, response.text
    missao = await session.scalar(
        select(FragMis).where(FragMis.n_doc == '8151')
    )

    body['id'] = missao.id
    del body['internacional']
    body['desc'] = 'Editada por cliente antigo'
    response = await _criar(client, token, body)

    assert response.status_code == HTTPStatus.OK, response.text
    await session.refresh(missao)
    assert missao.internacional is True


async def test_edicao_de_nacional_que_abre_lacuna_recusada(
    client, token, session, missao_base_payload
):
    body = _missao(missao_base_payload, 8152, [(SP, 0, 2), (RJ, 2, 4)])
    response = await _criar(client, token, body)
    assert response.status_code == HTTPStatus.OK, response.text
    missao = await session.scalar(
        select(FragMis).where(FragMis.n_doc == '8152')
    )

    body['id'] = missao.id
    body['pernoites'][1]['data_ini'] = _dia(3).isoformat()
    response = await _criar(client, token, body)

    assert response.status_code == HTTPStatus.BAD_REQUEST, response.text
    assert (
        'Pernoite em RIO DE JANEIRO-RJ deve começar em'
        in (response.json()['message'])
    )


async def test_pernoite_sem_noite_no_meio_recusado(
    client, token, missao_base_payload
):
    """RJ de zero noites entre dois trechos de SP não paga nada e serviria
    para contornar a cidade repetida."""
    body = _missao(
        missao_base_payload, 8161, [(SP, 0, 2), (RJ, 2, 2), (SP, 2, 4)]
    )
    response = await _criar(client, token, body)

    assert response.status_code == HTTPStatus.BAD_REQUEST, response.text
    assert (
        'Pernoite em RIO DE JANEIRO-RJ sem noite'
        in (response.json()['message'])
    )


async def test_ultimo_sem_noite_exige_meia_diaria(
    client, token, missao_base_payload
):
    body = _missao(missao_base_payload, 8162, [(SP, 0, 2), (RJ, 2, 2)])
    response = await _criar(client, token, body)

    assert response.status_code == HTTPStatus.BAD_REQUEST, response.text
    assert (
        'Pernoite em RIO DE JANEIRO-RJ sem noite'
        in (response.json()['message'])
    )

    body = _missao(
        missao_base_payload, 8163, [(SP, 0, 2), (RJ, 2, 2)], meia_ultimo=True
    )
    response = await _criar(client, token, body)
    assert response.status_code == HTTPStatus.OK, response.text


async def test_sobreposicao_nao_gera_mensagem_de_fim_espuria(
    client, token, missao_base_payload
):
    """RJ dentro de SP: o fim do período é o de SP, não o do último da
    ordenação; só a mensagem de sobreposição volta."""
    body = _missao(
        missao_base_payload, 8171, [(SP, 0, 4), (RJ, 1, 2)], regres=4
    )
    response = await _criar(client, token, body)

    assert response.status_code == HTTPStatus.BAD_REQUEST, response.text
    msg = response.json()['message']
    assert 'sobrepostas' in msg
    assert 'O último pernoite' not in msg


async def test_pernoite_fora_do_periodo_nao_duplica_mensagem(
    client, token, missao_base_payload
):
    body = _missao(missao_base_payload, 8172, [(SP, -1, 3)], afast=0)
    response = await _criar(client, token, body)

    assert response.status_code == HTTPStatus.BAD_REQUEST, response.text
    msg = response.json()['message']
    assert 'fora do período da missão' in msg
    assert 'deve começar na data do afastamento' not in msg
