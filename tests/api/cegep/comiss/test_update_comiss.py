"""
Testes para o endpoint PUT /cegep/comiss/{comiss_id}.

Este endpoint atualiza um comissionamento existente.
Requer autenticacao.

Regras de negocio:
- Nao pode haver conflito de datas com outros comissionamentos
- Nao pode excluir missoes do escopo ao alterar datas
"""

from datetime import date, datetime, time, timedelta
from http import HTTPStatus

import pytest

from fcontrol_api.services.custos import carregar_caches_custo
from fcontrol_api.services.missao import aplicar_custos_missao
from tests.factories import (
    ComissFactory,
    FragMisFactory,
    PernoiteFragFactory,
    UserFragFactory,
)

pytestmark = pytest.mark.anyio


@pytest.fixture
async def comiss_existente(session, users):
    """Cria um comissionamento para testes de update."""
    user, _ = users
    today = date.today()

    comiss = ComissFactory(
        user_id=user.id,
        data_ab=today,
        data_fc=today + timedelta(days=90),
    )
    session.add(comiss)
    await session.commit()
    await session.refresh(comiss)

    return comiss


@pytest.fixture
async def comiss_fechavel(session, users):
    """Comissionamento pronto para fechar: uma missão e completude 100%.

    A missão tem um pernoite e o cache de custos v2 gravado como no
    cadastro; `dias_cumprir` casa com os dias dela, então a única regra de
    `validar_fechamento_comiss` ainda em jogo é a da data de fechamento —
    que é o que os testes abaixo exercitam.
    Devolve `(comiss, regresso)` com o regresso já em `date`.
    """
    user, _ = users
    today = date.today()
    ini = today + timedelta(days=30)
    fim = today + timedelta(days=33)
    afast = datetime.combine(ini, time(8, 0))
    regres = datetime.combine(fim, time(18, 0))

    missao = FragMisFactory(afast=afast, regres=regres, acrec_desloc=False)
    session.add(missao)
    await session.flush()
    participante = UserFragFactory(
        frag_id=missao.id, user_id=user.id, sit='c', p_g=user.p_g
    )
    pernoite = PernoiteFragFactory(
        frag_id=missao.id, data_ini=ini, data_fim=fim
    )
    session.add_all([participante, pernoite])
    await session.flush()
    aplicar_custos_missao(
        missao,
        [participante],
        [pernoite],
        await carregar_caches_custo(session),
    )
    dias = missao.custos['totais'][f'{user.p_g}|c']['dias']

    comiss = ComissFactory(
        user_id=user.id,
        data_ab=today,
        data_fc=today + timedelta(days=90),
        dias_cumprir=dias,
    )
    session.add(comiss)
    await session.commit()
    await session.refresh(comiss)

    return comiss, regres.date()


def _payload_fechamento(comiss, user_id: int, data_fc: date) -> dict:
    """Payload de update que só muda status e data de fechamento."""
    return {
        'user_id': user_id,
        'status': 'fechado',
        'dep': comiss.dep,
        'data_ab': comiss.data_ab.isoformat(),
        'qtd_aj_ab': comiss.qtd_aj_ab,
        'valor_aj_ab': float(comiss.valor_aj_ab),
        'data_fc': data_fc.isoformat(),
        'qtd_aj_fc': comiss.qtd_aj_fc,
        'valor_aj_fc': float(comiss.valor_aj_fc),
        'dias_cumprir': comiss.dias_cumprir,
        'doc_prop': comiss.doc_prop,
        'doc_aut': comiss.doc_aut,
        'doc_enc': 'ENC-0001/2025',
    }


async def test_update_comiss_success(
    client, session, token, users, comiss_existente
):
    """Testa atualizacao de comissionamento com sucesso."""
    user, _ = users
    new_data_fc = (date.today() + timedelta(days=120)).isoformat()

    update_data = {
        'user_id': user.id,
        'status': 'aberto',
        'dep': True,
        'data_ab': comiss_existente.data_ab.isoformat(),
        'qtd_aj_ab': 2.0,
        'valor_aj_ab': 6000.00,
        'data_fc': new_data_fc,
        'qtd_aj_fc': 2.0,
        'valor_aj_fc': 6000.00,
        'dias_cumprir': 70,
        'doc_prop': comiss_existente.doc_prop,
        'doc_aut': comiss_existente.doc_aut,
        'doc_enc': 'ENC-0001/2025',
    }

    response = await client.put(
        f'/cegep/comiss/{comiss_existente.id}',
        headers={'Authorization': f'Bearer {token}'},
        json=update_data,
    )

    assert response.status_code == HTTPStatus.OK
    resp = response.json()
    assert resp['status'] == 'success'
    assert 'atualizado' in resp['message'].lower()

    # Verifica no banco
    await session.refresh(comiss_existente)
    assert comiss_existente.dep is True
    assert comiss_existente.valor_aj_ab == 6000.00
    assert comiss_existente.doc_enc == 'ENC-0001/2025'


async def test_update_comiss_not_found(client, token, users):
    """Testa atualizacao de comissionamento inexistente."""
    user, _ = users

    update_data = {
        'user_id': user.id,
        'status': 'aberto',
        'dep': False,
        'data_ab': date.today().isoformat(),
        'qtd_aj_ab': 1.5,
        'valor_aj_ab': 5000.00,
        'data_fc': (date.today() + timedelta(days=90)).isoformat(),
        'qtd_aj_fc': 1.5,
        'valor_aj_fc': 5000.00,
        'dias_cumprir': 60,
        'doc_prop': 'PROP-0001/2025',
        'doc_aut': 'AUT-0001/2025',
        'doc_enc': None,
    }

    response = await client.put(
        '/cegep/comiss/99999',
        headers={'Authorization': f'Bearer {token}'},
        json=update_data,
    )

    assert response.status_code == HTTPStatus.NOT_FOUND
    resp = response.json()
    assert 'encontrado' in resp['message'].lower()


async def test_update_comiss_date_conflict(
    client, session, token, users, comiss_existente
):
    """Testa que nao permite update com conflito de datas."""
    user, _ = users
    today = date.today()

    # Cria outro comissionamento (fechado) no futuro
    outro_comiss = ComissFactory(
        user_id=user.id,
        status='fechado',
        data_ab=today + timedelta(days=100),
        data_fc=today + timedelta(days=180),
    )
    session.add(outro_comiss)
    await session.commit()

    # Tenta atualizar com datas que conflitam
    update_data = {
        'user_id': user.id,
        'status': 'aberto',
        'dep': False,
        'data_ab': comiss_existente.data_ab.isoformat(),
        'qtd_aj_ab': 1.5,
        'valor_aj_ab': 5000.00,
        'data_fc': (today + timedelta(days=150)).isoformat(),  # Conflita
        'qtd_aj_fc': 1.5,
        'valor_aj_fc': 5000.00,
        'dias_cumprir': 60,
        'doc_prop': 'PROP-0001/2025',
        'doc_aut': 'AUT-0001/2025',
        'doc_enc': None,
    }

    response = await client.put(
        f'/cegep/comiss/{comiss_existente.id}',
        headers={'Authorization': f'Bearer {token}'},
        json=update_data,
    )

    assert response.status_code == HTTPStatus.BAD_REQUEST
    resp = response.json()
    assert 'conflito' in resp['message'].lower()


async def test_update_comiss_missoes_fora_escopo(
    client, session, token, users, comiss_existente
):
    """Testa que nao permite alterar datas excluindo missoes do escopo."""
    user, _ = users

    # Cria missao dentro do periodo atual
    afast = datetime.now() + timedelta(days=30)
    regres = datetime.now() + timedelta(days=33)

    missao = FragMisFactory(afast=afast, regres=regres)
    session.add(missao)
    await session.commit()
    await session.refresh(missao)

    user_frag = UserFragFactory(
        frag_id=missao.id,
        user_id=user.id,
        sit='c',
        p_g=user.p_g,
    )
    session.add(user_frag)
    await session.commit()

    # Tenta alterar data_fc para antes da missao
    update_data = {
        'user_id': user.id,
        'status': 'aberto',
        'dep': False,
        'data_ab': comiss_existente.data_ab.isoformat(),
        'qtd_aj_ab': 1.5,
        'valor_aj_ab': 5000.00,
        'data_fc': (date.today() + timedelta(days=20)).isoformat(),
        'qtd_aj_fc': 1.5,
        'valor_aj_fc': 5000.00,
        'dias_cumprir': 60,
        'doc_prop': 'PROP-0001/2025',
        'doc_aut': 'AUT-0001/2025',
        'doc_enc': None,
    }

    response = await client.put(
        f'/cegep/comiss/{comiss_existente.id}',
        headers={'Authorization': f'Bearer {token}'},
        json=update_data,
    )

    assert response.status_code == HTTPStatus.BAD_REQUEST
    resp = response.json()
    assert 'fora do escopo' in resp['message'].lower()


async def test_update_comiss_close_incompleto_rejeitado(
    client, session, token, users, comiss_existente
):
    """Fechar um comissionamento sem missões/completude → 400.

    Regra (validar_fechamento_comiss): exige ao menos uma missão vinculada,
    completude 100% e data_fc no dia de regresso da última missão. O
    `comiss_existente` não tem missões, então o fechamento é barrado.
    """
    user, _ = users

    update_data = {
        'user_id': user.id,
        'status': 'fechado',
        'dep': comiss_existente.dep,
        'data_ab': comiss_existente.data_ab.isoformat(),
        'qtd_aj_ab': comiss_existente.qtd_aj_ab,
        'valor_aj_ab': float(comiss_existente.valor_aj_ab),
        'data_fc': comiss_existente.data_fc.isoformat(),
        'qtd_aj_fc': comiss_existente.qtd_aj_fc,
        'valor_aj_fc': float(comiss_existente.valor_aj_fc),
        'dias_cumprir': comiss_existente.dias_cumprir,
        'doc_prop': comiss_existente.doc_prop,
        'doc_aut': comiss_existente.doc_aut,
        'doc_enc': 'ENC-0001/2025',
    }

    response = await client.put(
        f'/cegep/comiss/{comiss_existente.id}',
        headers={'Authorization': f'Bearer {token}'},
        json=update_data,
    )

    assert response.status_code == HTTPStatus.BAD_REQUEST
    assert 'missõ' in response.json()['message'].lower()


async def test_update_comiss_close_data_fc_dia_do_regresso(
    client, session, token, users, comiss_fechavel
):
    """Fechar com data_fc no dia de regresso da última missão → 200.

    A data de fechamento é o próprio dia do regresso, não o seguinte: o
    dia extra não pertencia a missão nenhuma e encostava a janela no
    comissionamento seguinte (`verificar_conflito_comiss` é inclusivo nas
    duas pontas).
    """
    user, _ = users
    comiss, regres = comiss_fechavel

    response = await client.put(
        f'/cegep/comiss/{comiss.id}',
        headers={'Authorization': f'Bearer {token}'},
        json=_payload_fechamento(comiss, user.id, regres),
    )

    assert response.status_code == HTTPStatus.OK

    await session.refresh(comiss)
    assert comiss.status == 'fechado'
    assert comiss.data_fc == regres


async def test_update_comiss_close_data_fc_dia_seguinte_rejeitado(
    client, token, users, comiss_fechavel
):
    """Fechar com data_fc no dia seguinte ao regresso → 400.

    Guarda contra a regra antiga: a missão continua no escopo (o filtro de
    período é inclusivo), então o que reprova é a data — e a mensagem tem
    que apontar o dia do regresso.
    """
    user, _ = users
    comiss, regres = comiss_fechavel

    response = await client.put(
        f'/cegep/comiss/{comiss.id}',
        headers={'Authorization': f'Bearer {token}'},
        json=_payload_fechamento(comiss, user.id, regres + timedelta(days=1)),
    )

    assert response.status_code == HTTPStatus.BAD_REQUEST
    msg = response.json()['message']
    assert 'data de fechamento' in msg.lower()
    assert regres.strftime('%d/%m/%Y') in msg


async def test_update_comiss_without_token(client, session, users):
    """Testa que requisicao sem token falha."""
    user, _ = users

    comiss = ComissFactory(user_id=user.id)
    session.add(comiss)
    await session.commit()
    await session.refresh(comiss)

    update_data = {
        'user_id': user.id,
        'status': 'fechado',
        'dep': False,
        'data_ab': comiss.data_ab.isoformat(),
        'qtd_aj_ab': 1.5,
        'valor_aj_ab': 5000.00,
        'data_fc': comiss.data_fc.isoformat(),
        'qtd_aj_fc': 1.5,
        'valor_aj_fc': 5000.00,
        'dias_cumprir': 60,
        'doc_prop': 'PROP-0001/2025',
        'doc_aut': 'AUT-0001/2025',
        'doc_enc': None,
    }

    response = await client.put(
        f'/cegep/comiss/{comiss.id}',
        json=update_data,
    )

    assert response.status_code == HTTPStatus.UNAUTHORIZED


@pytest.mark.parametrize(
    ('mudanca', 'esperado'),
    [
        *[({'qtd_aj_ab': q, 'qtd_aj_fc': q}, 200) for q in (0.5, 1.0, 2.0)],
        *[({'qtd_aj_ab': q}, 422) for q in (0, 1.3, 2.5)],
        *[({'qtd_aj_fc': q}, 422) for q in (0, 1.3, 2.5)],
        *[({'doc_prop': v}, 422) for v in ('', '   ')],
        *[({'doc_aut': v}, 422) for v in ('', '   ')],
    ],
)
async def test_update_comiss_contrato_de_escrita(
    client, token, users, comiss_existente, mudanca, esperado
):
    user, _ = users
    payload = _payload_fechamento(
        comiss_existente, user.id, comiss_existente.data_fc
    )

    response = await client.put(
        f'/cegep/comiss/{comiss_existente.id}',
        headers={'Authorization': f'Bearer {token}'},
        json={**payload, 'status': 'aberto', **mudanca},
    )

    assert response.status_code == esperado, response.text


async def test_update_fechado_qtd_inteira_nao_conta_como_mudanca(
    client, session, token, users
):
    """2.0 gravado e 2 no payload: sem 409 e sem log de alteração."""
    user, _ = users
    comiss = ComissFactory(
        user_id=user.id, status='fechado', qtd_aj_ab=2.0, qtd_aj_fc=1.0
    )
    session.add(comiss)
    await session.commit()
    headers = {'Authorization': f'Bearer {token}'}
    payload = _payload_fechamento(comiss, user.id, comiss.data_fc)

    response = await client.put(
        f'/cegep/comiss/{comiss.id}',
        headers=headers,
        json={
            **payload,
            'qtd_aj_ab': 2,
            'qtd_aj_fc': 1,
            'doc_enc': comiss.doc_enc,
        },
    )

    assert response.status_code == HTTPStatus.OK, response.text
    detalhe = await client.get(f'/cegep/comiss/{comiss.id}', headers=headers)
    assert detalhe.json()['data']['logs'] == []
