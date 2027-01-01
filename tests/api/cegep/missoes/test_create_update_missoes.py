"""
Testes para o endpoint POST /cegep/missoes/.

Este endpoint cria ou atualiza missoes.
Requer autenticacao.
"""

from datetime import date, datetime, time, timedelta
from decimal import Decimal
from http import HTTPStatus

import pytest
from sqlalchemy.future import select

from fcontrol_api.models.cegep.missoes import (
    FragEtiqueta,
    FragMis,
    PernoiteFrag,
    UserFrag,
)
from fcontrol_api.services.custos.formato import (
    CacheMissaoV2,
    chave_combinacao,
)
from tests.factories import (
    ComissFactory,
    EtiquetaFactory,
    FragMisFactory,
    PernoiteFragFactory,
    UserFragFactory,
)

pytestmark = pytest.mark.anyio


def _get_posto_for_pg(p_g: str) -> dict:
    """Retorna o dict do posto/graduacao para uso em payloads."""
    postos = {
        'cb': {
            'ant': 15,
            'short': 'cb',
            'mid': 'cabo',
            'long': 'cabo',
            'circulo': 'praça',
        },
        '2s': {
            'ant': 13,
            'short': '2s',
            'mid': '2º sgt',
            'long': 'segundo sargento',
            'circulo': 'grad',
        },
        '3s': {
            'ant': 14,
            'short': '3s',
            'mid': '3º sgt',
            'long': 'terceiro sargento',
            'circulo': 'grad',
        },
        '1t': {
            'ant': 8,
            'short': '1t',
            'mid': '1º ten',
            'long': 'primeiro tenente',
            'circulo': 'of_sub',
        },
        'cp': {
            'ant': 7,
            'short': 'cp',
            'mid': 'cap',
            'long': 'capitão',
            'circulo': 'of_int',
        },
    }
    return postos.get(p_g, postos['cb'])


def _build_user_payload(user, sit='d') -> dict:
    """Constroi o payload do usuario para a missao."""
    posto = _get_posto_for_pg(user.p_g)
    return {
        'user_id': user.id,
        'p_g': user.p_g,
        'sit': sit,
        'user': {
            'id': user.id,
            'nome_guerra': user.nome_guerra,
            'nome_completo': user.nome_completo,
            'p_g': user.p_g,
            'esp': user.esp,
            'posto': posto,
            'id_fab': user.id_fab,
            'saram': user.saram,
            'active': True,
            'unidade': user.unidade,
            'ult_promo': (
                user.ult_promo.isoformat() if user.ult_promo else None
            ),
            'ant_rel': user.ant_rel,
        },
    }


# ============ P1 - TESTES CRITICOS ============


async def test_create_missao_success(
    client, session, token, missao_base_payload
):
    """Testa criacao de missao simples com sit='d'."""
    response = await client.post(
        '/cegep/missoes/',
        headers={'Authorization': f'Bearer {token}'},
        json=missao_base_payload,
    )

    assert response.status_code == HTTPStatus.OK
    resp = response.json()
    assert resp['status'] == 'success'
    assert 'salva' in resp['message'].lower()

    # Verifica no banco
    db_missao = await session.scalar(
        select(FragMis).where(FragMis.n_doc == '3001')
    )
    assert db_missao is not None
    assert db_missao.desc == 'Missao via payload'


async def test_create_missao_without_token(client, missao_base_payload):
    """Testa que requisicao sem token falha."""
    response = await client.post('/cegep/missoes/', json=missao_base_payload)

    assert response.status_code == HTTPStatus.UNAUTHORIZED


async def test_create_missao_missing_required_field(client, token):
    """Testa que campo obrigatorio faltando falha."""
    # Falta o campo 'desc'
    payload = {
        'n_doc': 3002,
        'tipo_doc': 'om',
        'indenizavel': True,
        'acrec_desloc': False,
        'afast': datetime.now().isoformat(),
        'regres': (datetime.now() + timedelta(days=3)).isoformat(),
        'obs': 'Obs',
        'tipo': 'adm',
        'pernoites': [],
        'users': [],
    }

    response = await client.post(
        '/cegep/missoes/',
        headers={'Authorization': f'Bearer {token}'},
        json=payload,
    )

    assert response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY


async def test_create_missao_sem_pernoite_e_recusada(
    client, session, token, missao_base_payload
):
    """Não existe missão sem pernoite: 400, junto dos demais erros."""
    payload = {**missao_base_payload, 'pernoites': []}
    payload['regres'] = payload['afast']

    response = await client.post(
        '/cegep/missoes/',
        headers={'Authorization': f'Bearer {token}'},
        json=payload,
    )

    assert response.status_code == HTTPStatus.BAD_REQUEST, response.text
    mensagem = response.json()['message']
    assert '- A missão precisa de ao menos um pernoite' in mensagem
    assert '- A data de regresso deve ser posterior' in mensagem
    assert not await session.scalar(
        select(FragMis).where(FragMis.n_doc == '3001')
    )


async def test_update_missao_sem_pernoite_e_recusada(
    client, session, token, missao_existente, missao_base_payload
):
    payload = {
        **missao_base_payload,
        'id': missao_existente.id,
        'n_doc': missao_existente.n_doc,
        'pernoites': [],
    }

    response = await client.post(
        '/cegep/missoes/',
        headers={'Authorization': f'Bearer {token}'},
        json=payload,
    )

    assert response.status_code == HTTPStatus.BAD_REQUEST, response.text
    assert (
        '- A missão precisa de ao menos um pernoite'
        in response.json()['message']
    )
    await session.refresh(missao_existente)
    assert missao_existente.desc != payload['desc']


async def test_update_missao_success(
    client, session, token, missao_existente, users
):
    """Testa atualizacao de missao existente."""
    user, _ = users
    today = date.today()

    payload = {
        'id': missao_existente.id,
        'n_doc': missao_existente.n_doc,
        'tipo_doc': missao_existente.tipo_doc,
        'indenizavel': True,
        'acrec_desloc': True,  # Alterado
        'afast': datetime.combine(
            today + timedelta(days=10), time(8, 0)
        ).isoformat(),
        'regres': datetime.combine(
            today + timedelta(days=15), time(18, 0)
        ).isoformat(),
        'desc': 'Missao atualizada',  # Alterado
        'obs': 'Nova obs',
        'tipo': 'adm',
        'pernoites': [
            {
                'acrec_desloc': False,
                'data_ini': (today + timedelta(days=10)).isoformat(),
                'data_fim': (today + timedelta(days=15)).isoformat(),
                'meia_diaria': False,
                'obs': '',
                'cidade_id': 3550308,
                'cidade': {
                    'codigo': 3550308,
                    'nome': 'Sao Paulo',
                    'uf': 'SP',
                },
            }
        ],
        'users': [_build_user_payload(user, 'd')],
        'etiquetas': [],
    }

    response = await client.post(
        '/cegep/missoes/',
        headers={'Authorization': f'Bearer {token}'},
        json=payload,
    )

    assert response.status_code == HTTPStatus.OK
    resp = response.json()
    assert resp['status'] == 'success'

    # Verifica no banco
    await session.refresh(missao_existente)
    assert missao_existente.desc == 'Missao atualizada'
    assert missao_existente.acrec_desloc is True


async def _criar_missao(client, token, payload) -> int:
    """Cria a missao via POST e devolve o id lido da listagem por n_doc."""
    response = await client.post(
        '/cegep/missoes/',
        headers={'Authorization': f'Bearer {token}'},
        json=payload,
    )
    assert response.status_code == HTTPStatus.OK, response.text
    listagem = await client.get(
        '/cegep/missoes/',
        params={'n_doc': payload['n_doc']},
        headers={'Authorization': f'Bearer {token}'},
    )
    return listagem.json()['data'][0]['id']


async def _detalhe_missao(client, token, missao_id) -> dict:
    response = await client.get(
        f'/cegep/missoes/{missao_id}',
        headers={'Authorization': f'Bearer {token}'},
    )
    assert response.status_code == HTTPStatus.OK, response.text
    return response.json()['data']


async def test_create_missao_internacional_persiste(
    client, token, missao_base_payload
):
    """internacional=true na criacao e gravado e volta no detalhe."""
    missao_base_payload['internacional'] = True

    missao_id = await _criar_missao(client, token, missao_base_payload)

    detalhe = await _detalhe_missao(client, token, missao_id)
    assert detalhe['internacional'] is True


async def test_create_missao_sem_internacional_e_false(
    client, token, missao_base_payload
):
    """Sem o campo no payload, a missao criada e nacional."""
    assert 'internacional' not in missao_base_payload

    missao_id = await _criar_missao(client, token, missao_base_payload)

    detalhe = await _detalhe_missao(client, token, missao_id)
    assert detalhe['internacional'] is False


async def test_update_missao_internacional_grava_log_before_after(
    client, token, missao_base_payload
):
    """Alterar internacional true->false grava log com before/after."""
    missao_base_payload['internacional'] = True
    missao_id = await _criar_missao(client, token, missao_base_payload)

    edicao = {
        **missao_base_payload,
        'id': missao_id,
        'internacional': False,
    }
    response = await client.post(
        '/cegep/missoes/',
        headers={'Authorization': f'Bearer {token}'},
        json=edicao,
    )
    assert response.status_code == HTTPStatus.OK, response.text

    detalhe = await _detalhe_missao(client, token, missao_id)
    assert detalhe['internacional'] is False
    log_update = next(
        log for log in detalhe['logs'] if log['action'] == 'update'
    )
    assert log_update['before']['internacional'] is True
    assert log_update['after']['internacional'] is False


async def test_update_missao_sem_internacional_preserva_valor(
    client, token, missao_base_payload
):
    """Cliente que nao envia o campo nao zera uma missao internacional."""
    missao_base_payload['internacional'] = True
    missao_id = await _criar_missao(client, token, missao_base_payload)

    edicao = {**missao_base_payload, 'id': missao_id, 'desc': 'Editada'}
    del edicao['internacional']
    response = await client.post(
        '/cegep/missoes/',
        headers={'Authorization': f'Bearer {token}'},
        json=edicao,
    )
    assert response.status_code == HTTPStatus.OK, response.text

    detalhe = await _detalhe_missao(client, token, missao_id)
    assert detalhe['desc'] == 'Editada'
    assert detalhe['internacional'] is True
    log_update = next(
        log for log in detalhe['logs'] if log['action'] == 'update'
    )
    assert log_update['before']['internacional'] is True
    assert log_update['after']['internacional'] is True


async def test_create_missao_sem_status_e_regular(
    client, token, missao_base_payload
):
    """Sem o campo no payload, a missao criada e regular."""
    assert 'status' not in missao_base_payload

    missao_id = await _criar_missao(client, token, missao_base_payload)

    detalhe = await _detalhe_missao(client, token, missao_id)
    assert detalhe['status'] == 'regular'


async def test_create_missao_pendente_persiste(
    client, token, missao_base_payload
):
    """status=pendente na criacao e gravado e volta no detalhe."""
    missao_base_payload['status'] = 'pendente'

    missao_id = await _criar_missao(client, token, missao_base_payload)

    detalhe = await _detalhe_missao(client, token, missao_id)
    assert detalhe['status'] == 'pendente'


async def test_create_missao_status_invalido(
    client, token, missao_base_payload
):
    """Status fora da lista devolve 422."""
    missao_base_payload['status'] = 'xyz'

    response = await client.post(
        '/cegep/missoes/',
        headers={'Authorization': f'Bearer {token}'},
        json=missao_base_payload,
    )

    assert response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY


async def test_update_missao_status_grava_log_before_after(
    client, token, missao_base_payload
):
    """Alterar status pendente->regular grava log com before/after."""
    missao_base_payload['status'] = 'pendente'
    missao_id = await _criar_missao(client, token, missao_base_payload)

    edicao = {**missao_base_payload, 'id': missao_id, 'status': 'regular'}
    response = await client.post(
        '/cegep/missoes/',
        headers={'Authorization': f'Bearer {token}'},
        json=edicao,
    )
    assert response.status_code == HTTPStatus.OK, response.text

    detalhe = await _detalhe_missao(client, token, missao_id)
    assert detalhe['status'] == 'regular'
    log_update = next(
        log for log in detalhe['logs'] if log['action'] == 'update'
    )
    assert log_update['before']['status'] == 'pendente'
    assert log_update['after']['status'] == 'regular'


async def test_update_missao_sem_status_preserva_valor(
    client, token, missao_base_payload
):
    """Cliente que nao envia o campo nao regulariza uma missao pendente."""
    missao_base_payload['status'] = 'pendente'
    missao_id = await _criar_missao(client, token, missao_base_payload)

    edicao = {**missao_base_payload, 'id': missao_id, 'desc': 'Editada'}
    del edicao['status']
    response = await client.post(
        '/cegep/missoes/',
        headers={'Authorization': f'Bearer {token}'},
        json=edicao,
    )
    assert response.status_code == HTTPStatus.OK, response.text

    detalhe = await _detalhe_missao(client, token, missao_id)
    assert detalhe['desc'] == 'Editada'
    assert detalhe['status'] == 'pendente'
    log_update = next(
        log for log in detalhe['logs'] if log['action'] == 'update'
    )
    assert log_update['before']['status'] == 'pendente'
    assert log_update['after']['status'] == 'pendente'


async def test_update_missao_not_found(client, token, missao_base_payload):
    """Testa atualizacao de missao inexistente."""
    payload = missao_base_payload.copy()
    payload['id'] = 99999

    response = await client.post(
        '/cegep/missoes/',
        headers={'Authorization': f'Bearer {token}'},
        json=payload,
    )

    assert response.status_code == HTTPStatus.NOT_FOUND


# ============ P2 - TESTES IMPORTANTES ============


async def test_create_missao_with_comiss_valid(
    client, session, token, missao_payload_comiss
):
    """Testa criacao de missao com sit='c' e comiss valido."""
    response = await client.post(
        '/cegep/missoes/',
        headers={'Authorization': f'Bearer {token}'},
        json=missao_payload_comiss,
    )

    assert response.status_code == HTTPStatus.OK
    resp = response.json()
    assert resp['status'] == 'success'


async def test_create_missao_comiss_without_comissionamento(
    client, token, missao_base_payload
):
    """Testa que sit='c' sem comissionamento falha."""
    payload = missao_base_payload.copy()
    payload['users'] = [missao_base_payload['users'][0].copy()]
    payload['users'][0]['sit'] = 'c'  # Comissionado

    response = await client.post(
        '/cegep/missoes/',
        headers={'Authorization': f'Bearer {token}'},
        json=payload,
    )

    assert response.status_code == HTTPStatus.BAD_REQUEST
    assert 'comissionad' in response.json()['message'].lower()


async def test_create_missao_comiss_outside_period(
    client, session, token, user_with_comiss
):
    """Testa que missao fora do periodo do comiss falha."""
    user, comiss = user_with_comiss
    today = date.today()

    # Missao fora do periodo do comissionamento
    afast_date = today + timedelta(days=100)  # Fora do comiss.data_fc
    regres_date = today + timedelta(days=105)

    payload = {
        'n_doc': 7001,
        'tipo_doc': 'om',
        'indenizavel': True,
        'acrec_desloc': False,
        'afast': datetime.combine(afast_date, time(8, 0)).isoformat(),
        'regres': datetime.combine(regres_date, time(18, 0)).isoformat(),
        'desc': 'Missao fora periodo',
        'obs': '',
        'tipo': 'adm',
        'pernoites': [
            {
                'acrec_desloc': False,
                'data_ini': afast_date.isoformat(),
                'data_fim': regres_date.isoformat(),
                'meia_diaria': False,
                'obs': '',
                'cidade_id': 3550308,
                'cidade': {
                    'codigo': 3550308,
                    'nome': 'Sao Paulo',
                    'uf': 'SP',
                },
            }
        ],
        'users': [_build_user_payload(user, 'c')],
        'etiquetas': [],
    }

    response = await client.post(
        '/cegep/missoes/',
        headers={'Authorization': f'Bearer {token}'},
        json=payload,
    )

    assert response.status_code == HTTPStatus.BAD_REQUEST
    assert 'período' in response.json()['message'].lower()


async def test_create_missao_conflict_overlapping_dates(
    client, token, missao_existente, users
):
    """Testa conflito de sobreposicao de datas."""
    user, _ = users
    today = date.today()

    # Missao_existente: dias 10-15
    # Nova missao: dias 12-18 (sobreposicao)
    payload = {
        'n_doc': 8001,
        'tipo_doc': 'om',
        'indenizavel': True,
        'acrec_desloc': False,
        'afast': datetime.combine(
            today + timedelta(days=12), time(8, 0)
        ).isoformat(),
        'regres': datetime.combine(
            today + timedelta(days=18), time(18, 0)
        ).isoformat(),
        'desc': 'Missao conflitante',
        'obs': '',
        'tipo': 'adm',
        'pernoites': [
            {
                'acrec_desloc': False,
                'data_ini': (today + timedelta(days=12)).isoformat(),
                'data_fim': (today + timedelta(days=18)).isoformat(),
                'meia_diaria': False,
                'obs': '',
                'cidade_id': 3550308,
                'cidade': {
                    'codigo': 3550308,
                    'nome': 'Sao Paulo',
                    'uf': 'SP',
                },
            }
        ],
        'users': [_build_user_payload(user, 'd')],
        'etiquetas': [],
    }

    response = await client.post(
        '/cegep/missoes/',
        headers={'Authorization': f'Bearer {token}'},
        json=payload,
    )

    assert response.status_code == HTTPStatus.BAD_REQUEST
    assert 'sobreposição' in response.json()['message'].lower()


async def test_create_missao_conflict_meia_diaria_anterior(
    client, token, missao_com_meia_diaria, users
):
    """Testa conflito: meia-diaria anterior conflita com afastamento."""
    user, _ = users
    today = date.today()

    # Missao_com_meia_diaria: termina dia 25 com meia_diaria=True
    # Nova missao: afasta no dia 25 (conflito)
    payload = {
        'n_doc': 8002,
        'tipo_doc': 'om',
        'indenizavel': True,
        'acrec_desloc': False,
        'afast': datetime.combine(
            today + timedelta(days=25), time(8, 0)
        ).isoformat(),
        'regres': datetime.combine(
            today + timedelta(days=30), time(18, 0)
        ).isoformat(),
        'desc': 'Missao conflito meia diaria',
        'obs': '',
        'tipo': 'adm',
        'pernoites': [
            {
                'acrec_desloc': False,
                'data_ini': (today + timedelta(days=25)).isoformat(),
                'data_fim': (today + timedelta(days=30)).isoformat(),
                'meia_diaria': False,
                'obs': '',
                'cidade_id': 3550308,
                'cidade': {
                    'codigo': 3550308,
                    'nome': 'Sao Paulo',
                    'uf': 'SP',
                },
            }
        ],
        'users': [_build_user_payload(user, 'd')],
        'etiquetas': [],
    }

    response = await client.post(
        '/cegep/missoes/',
        headers={'Authorization': f'Bearer {token}'},
        json=payload,
    )

    assert response.status_code == HTTPStatus.BAD_REQUEST
    assert 'meia diária' in response.json()['message'].lower()


async def test_create_missao_conflict_meia_diaria_nova(
    client, session, token, users
):
    """Testa conflito: meia-diaria nova conflita com proxima missao."""
    user, _ = users
    today = date.today()

    # Criar missao existente que afasta no dia 50
    missao_existente = FragMisFactory(
        n_doc='8003',
        afast=datetime.combine(today + timedelta(days=50), time(8, 0)),
        regres=datetime.combine(today + timedelta(days=55), time(18, 0)),
    )
    session.add(missao_existente)
    await session.flush()

    pernoite = PernoiteFragFactory(
        frag_id=missao_existente.id,
        cidade_id=3550308,
        data_ini=today + timedelta(days=50),
        data_fim=today + timedelta(days=55),
        meia_diaria=False,
    )
    session.add(pernoite)

    user_frag = UserFragFactory(
        frag_id=missao_existente.id, user_id=user.id, sit='d', p_g=user.p_g
    )
    session.add(user_frag)
    await session.commit()

    # Nova missao: termina dia 50 com meia_diaria=True (conflito)
    payload = {
        'n_doc': 8004,
        'tipo_doc': 'om',
        'indenizavel': True,
        'acrec_desloc': False,
        'afast': datetime.combine(
            today + timedelta(days=45), time(8, 0)
        ).isoformat(),
        'regres': datetime.combine(
            today + timedelta(days=50), time(12, 0)
        ).isoformat(),
        'desc': 'Missao com meia diaria conflitante',
        'obs': '',
        'tipo': 'adm',
        'pernoites': [
            {
                'acrec_desloc': False,
                'data_ini': (today + timedelta(days=45)).isoformat(),
                'data_fim': (today + timedelta(days=50)).isoformat(),
                'meia_diaria': True,  # Meia diaria que conflita
                'obs': '',
                'cidade_id': 3550308,
                'cidade': {
                    'codigo': 3550308,
                    'nome': 'Sao Paulo',
                    'uf': 'SP',
                },
            }
        ],
        'users': [_build_user_payload(user, 'd')],
        'etiquetas': [],
    }

    response = await client.post(
        '/cegep/missoes/',
        headers={'Authorization': f'Bearer {token}'},
        json=payload,
    )

    assert response.status_code == HTTPStatus.BAD_REQUEST
    assert 'meia diária' in response.json()['message'].lower()


async def test_create_missao_with_etiquetas(
    client, session, token, missao_base_payload
):
    """Testa criacao de missao com etiquetas."""
    # Criar etiqueta
    etiqueta = EtiquetaFactory(nome='Test Etiqueta')
    session.add(etiqueta)
    await session.commit()
    await session.refresh(etiqueta)

    payload = missao_base_payload.copy()
    payload['n_doc'] = 8005
    payload['etiquetas'] = [
        {
            'id': etiqueta.id,
            'nome': etiqueta.nome,
            'cor': etiqueta.cor,
        }
    ]

    response = await client.post(
        '/cegep/missoes/',
        headers={'Authorization': f'Bearer {token}'},
        json=payload,
    )

    assert response.status_code == HTTPStatus.OK

    # Verifica no banco pela tabela associativa
    db_missao = await session.scalar(
        select(FragMis).where(FragMis.n_doc == '8005')
    )
    assert db_missao is not None

    # Verificar relacao na tabela associativa
    frag_etiq = await session.scalar(
        select(FragEtiqueta).where(
            FragEtiqueta.frag_id == db_missao.id,
            FragEtiqueta.etiqueta_id == etiqueta.id,
        )
    )
    assert frag_etiq is not None


# ============ P3 - TESTES DE COBERTURA ============


async def test_create_missao_verifica_custos_structure(
    client, session, token, missao_base_payload
):
    """Testa que custos sao calculados e tem estrutura correta."""
    payload = missao_base_payload.copy()
    payload['n_doc'] = 9001

    response = await client.post(
        '/cegep/missoes/',
        headers={'Authorization': f'Bearer {token}'},
        json=payload,
    )

    assert response.status_code == HTTPStatus.OK

    # Verifica estrutura do JSONB custos
    db_missao = await session.scalar(
        select(FragMis).where(FragMis.n_doc == '9001')
    )
    assert db_missao is not None
    assert db_missao.custos is not None
    cache = CacheMissaoV2.model_validate(db_missao.custos)
    assert cache.meta.versao_formula == 2
    assert len(cache.pernoites) == 1
    chave = chave_combinacao(payload['users'][0]['p_g'], 'd')
    assert set(cache.totais) == {chave}


async def test_create_missao_sit_g_calcula_grat_rep(
    client, session, token, users
):
    """Testa que sit='g' (Grat Rep) calcula 2% do soldo."""
    user, _ = users
    today = date.today()

    payload = {
        'n_doc': 9002,
        'tipo_doc': 'om',
        'indenizavel': True,
        'acrec_desloc': False,
        'afast': datetime.combine(
            today + timedelta(days=60), time(8, 0)
        ).isoformat(),
        'regres': datetime.combine(
            today + timedelta(days=65), time(18, 0)
        ).isoformat(),
        'desc': 'Missao Grat Rep',
        'obs': '',
        'tipo': 'adm',
        'pernoites': [
            {
                'acrec_desloc': False,
                'data_ini': (today + timedelta(days=60)).isoformat(),
                'data_fim': (today + timedelta(days=65)).isoformat(),
                'meia_diaria': False,
                'obs': '',
                'cidade_id': 3550308,
                'cidade': {
                    'codigo': 3550308,
                    'nome': 'Sao Paulo',
                    'uf': 'SP',
                },
            }
        ],
        'users': [_build_user_payload(user, 'g')],  # Grat Rep
        'etiquetas': [],
    }

    response = await client.post(
        '/cegep/missoes/',
        headers={'Authorization': f'Bearer {token}'},
        json=payload,
    )

    assert response.status_code == HTTPStatus.OK

    db_missao = await session.scalar(
        select(FragMis).where(FragMis.n_doc == '9002')
    )
    assert db_missao is not None
    assert db_missao.custos is not None


async def test_create_missao_acrec_desloc_adds_value(
    client, session, token, users
):
    """Testa que acrec_desloc adiciona R$95."""
    user, _ = users
    today = date.today()

    payload = {
        'n_doc': 9003,
        'tipo_doc': 'om',
        'indenizavel': True,
        'acrec_desloc': True,  # Com acrescimo deslocamento
        'afast': datetime.combine(
            today + timedelta(days=70), time(8, 0)
        ).isoformat(),
        'regres': datetime.combine(
            today + timedelta(days=75), time(18, 0)
        ).isoformat(),
        'desc': 'Missao com acrec desloc',
        'obs': '',
        'tipo': 'adm',
        'pernoites': [
            {
                'acrec_desloc': True,
                'data_ini': (today + timedelta(days=70)).isoformat(),
                'data_fim': (today + timedelta(days=75)).isoformat(),
                'meia_diaria': False,
                'obs': '',
                'cidade_id': 3550308,
                'cidade': {
                    'codigo': 3550308,
                    'nome': 'Sao Paulo',
                    'uf': 'SP',
                },
            }
        ],
        'users': [_build_user_payload(user, 'd')],
        'etiquetas': [],
    }

    response = await client.post(
        '/cegep/missoes/',
        headers={'Authorization': f'Bearer {token}'},
        json=payload,
    )

    assert response.status_code == HTTPStatus.OK

    db_missao = await session.scalar(
        select(FragMis).where(FragMis.n_doc == '9003')
    )
    assert db_missao is not None
    cache = CacheMissaoV2.model_validate(db_missao.custos)
    # Verifica que acrec_desloc foi considerado
    total = cache.totais[chave_combinacao(user.p_g, 'd')]
    assert total.acrescimo_missao == Decimal('95.00')


async def test_create_missao_multiple_pernoites(client, session, token, users):
    """Testa criacao de missao com multiplos pernoites."""
    user, _ = users
    today = date.today()

    payload = {
        'n_doc': 9004,
        'tipo_doc': 'om',
        'indenizavel': True,
        'acrec_desloc': False,
        'afast': datetime.combine(
            today + timedelta(days=80), time(8, 0)
        ).isoformat(),
        'regres': datetime.combine(
            today + timedelta(days=90), time(18, 0)
        ).isoformat(),
        'desc': 'Missao multiplos pernoites',
        'obs': '',
        'tipo': 'adm',
        'pernoites': [
            {
                'acrec_desloc': False,
                'data_ini': (today + timedelta(days=80)).isoformat(),
                'data_fim': (today + timedelta(days=85)).isoformat(),
                'meia_diaria': False,
                'obs': '',
                'cidade_id': 3550308,  # SP
                'cidade': {
                    'codigo': 3550308,
                    'nome': 'Sao Paulo',
                    'uf': 'SP',
                },
            },
            {
                'acrec_desloc': False,
                'data_ini': (today + timedelta(days=85)).isoformat(),
                'data_fim': (today + timedelta(days=90)).isoformat(),
                'meia_diaria': False,
                'obs': '',
                'cidade_id': 3304557,  # RJ
                'cidade': {
                    'codigo': 3304557,
                    'nome': 'Rio de Janeiro',
                    'uf': 'RJ',
                },
            },
        ],
        'users': [_build_user_payload(user, 'd')],
        'etiquetas': [],
    }

    response = await client.post(
        '/cegep/missoes/',
        headers={'Authorization': f'Bearer {token}'},
        json=payload,
    )

    assert response.status_code == HTTPStatus.OK

    # Verifica pernoites no banco
    db_missao = await session.scalar(
        select(FragMis).where(FragMis.n_doc == '9004')
    )
    pernoites = await session.scalars(
        select(PernoiteFrag).where(PernoiteFrag.frag_id == db_missao.id)
    )
    pernoites_list = pernoites.all()
    assert len(pernoites_list) == 2


async def test_create_missao_multiple_users(client, session, token, users):
    """Testa criacao de missao com multiplos usuarios."""
    user, other_user = users
    today = date.today()

    payload = {
        'n_doc': 9005,
        'tipo_doc': 'om',
        'indenizavel': True,
        'acrec_desloc': False,
        'afast': datetime.combine(
            today + timedelta(days=100), time(8, 0)
        ).isoformat(),
        'regres': datetime.combine(
            today + timedelta(days=105), time(18, 0)
        ).isoformat(),
        'desc': 'Missao multiplos usuarios',
        'obs': '',
        'tipo': 'adm',
        'pernoites': [
            {
                'acrec_desloc': False,
                'data_ini': (today + timedelta(days=100)).isoformat(),
                'data_fim': (today + timedelta(days=105)).isoformat(),
                'meia_diaria': False,
                'obs': '',
                'cidade_id': 3550308,
                'cidade': {
                    'codigo': 3550308,
                    'nome': 'Sao Paulo',
                    'uf': 'SP',
                },
            }
        ],
        'users': [
            _build_user_payload(user, 'd'),
            _build_user_payload(other_user, 'd'),
        ],
        'etiquetas': [],
    }

    response = await client.post(
        '/cegep/missoes/',
        headers={'Authorization': f'Bearer {token}'},
        json=payload,
    )

    assert response.status_code == HTTPStatus.OK

    # Verifica users_frag no banco
    db_missao = await session.scalar(
        select(FragMis).where(FragMis.n_doc == '9005')
    )
    users_frag = await session.scalars(
        select(UserFrag).where(UserFrag.frag_id == db_missao.id)
    )
    users_frag_list = users_frag.all()
    assert len(users_frag_list) == 2


async def test_create_missao_no_pernoite_on_regres_date(
    client, session, token, users
):
    """Cobre branch IndexError em verificar_conflitos.

    Quando nenhum pernoite tem data_fim == regres.date(),
    check_md_ult_pnt recebe False e a missao e criada normalmente. Desde a
    regra de encadeamento, esse ramo só é alcançável em missão internacional.
    """
    user, _ = users
    today = date.today()

    # Pernoites terminam ANTES do regres_date
    afast_date = today + timedelta(days=110)
    mid_date = today + timedelta(days=113)
    regres_date = today + timedelta(days=115)

    payload = {
        'n_doc': 9010,
        'tipo_doc': 'om',
        'indenizavel': True,
        'acrec_desloc': False,
        'afast': datetime.combine(afast_date, time(8, 0)).isoformat(),
        'regres': datetime.combine(regres_date, time(18, 0)).isoformat(),
        'desc': 'Missao sem pernoite no regres',
        # Internacional: o layout de pernoites deste teste não segue o
        # encadeamento exigido de missão nacional, que não é o assunto aqui.
        'internacional': True,
        'obs': '',
        'tipo': 'adm',
        'pernoites': [
            {
                'acrec_desloc': False,
                'data_ini': afast_date.isoformat(),
                'data_fim': mid_date.isoformat(),
                'meia_diaria': False,
                'obs': '',
                'cidade_id': 3550308,
                'cidade': {
                    'codigo': 3550308,
                    'nome': 'Sao Paulo',
                    'uf': 'SP',
                },
            },
        ],
        'users': [_build_user_payload(user, 'd')],
        'etiquetas': [],
    }

    response = await client.post(
        '/cegep/missoes/',
        headers={'Authorization': f'Bearer {token}'},
        json=payload,
    )

    assert response.status_code == HTTPStatus.OK

    db_missao = await session.scalar(
        select(FragMis).where(FragMis.n_doc == '9010')
    )
    assert db_missao is not None


async def test_update_missao_recalcula_comiss(
    client, session, token, user_with_comiss
):
    """Testa que atualizar missao recalcula comiss."""
    user, comiss = user_with_comiss
    today = date.today()

    # Criar missao inicial
    afast_date = today + timedelta(days=5)
    regres_date = today + timedelta(days=10)

    missao = FragMisFactory(
        n_doc='9006',
        afast=datetime.combine(afast_date, time(8, 0)),
        regres=datetime.combine(regres_date, time(18, 0)),
    )
    session.add(missao)
    await session.flush()

    pernoite = PernoiteFragFactory(
        frag_id=missao.id,
        cidade_id=3550308,
        data_ini=afast_date,
        data_fim=regres_date,
    )
    session.add(pernoite)

    user_frag = UserFragFactory(
        frag_id=missao.id, user_id=user.id, sit='c', p_g=user.p_g
    )
    session.add(user_frag)
    await session.commit()

    # Atualizar missao
    payload = {
        'id': missao.id,
        'n_doc': 9006,
        'tipo_doc': 'om',
        'indenizavel': True,
        'acrec_desloc': False,
        'afast': datetime.combine(afast_date, time(8, 0)).isoformat(),
        'regres': datetime.combine(
            regres_date + timedelta(days=2),
            time(18, 0),  # Alterado
        ).isoformat(),
        'desc': 'Missao recalculo comiss',
        'obs': '',
        'tipo': 'adm',
        'pernoites': [
            {
                'acrec_desloc': False,
                'data_ini': afast_date.isoformat(),
                'data_fim': (regres_date + timedelta(days=2)).isoformat(),
                'meia_diaria': False,
                'obs': '',
                'cidade_id': 3550308,
                'cidade': {
                    'codigo': 3550308,
                    'nome': 'Sao Paulo',
                    'uf': 'SP',
                },
            }
        ],
        'users': [_build_user_payload(user, 'c')],
        'etiquetas': [],
    }

    response = await client.post(
        '/cegep/missoes/',
        headers={'Authorization': f'Bearer {token}'},
        json=payload,
    )

    assert response.status_code == HTTPStatus.OK

    # Verifica que comiss foi atualizado
    await session.refresh(comiss)
    assert comiss.cache_calc is not None


# ============ P4 - EDGE CASES ============


async def test_create_missao_invalid_tipo_doc(
    client, token, missao_base_payload
):
    """Testa que tipo_doc invalido falha."""
    payload = missao_base_payload.copy()
    payload['tipo_doc'] = 'XX'  # Invalido

    response = await client.post(
        '/cegep/missoes/',
        headers={'Authorization': f'Bearer {token}'},
        json=payload,
    )

    assert response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY


async def test_create_missao_invalid_tipo(client, token, missao_base_payload):
    """Testa que tipo invalido falha."""
    payload = missao_base_payload.copy()
    payload['tipo'] = 'YY'  # Invalido

    response = await client.post(
        '/cegep/missoes/',
        headers={'Authorization': f'Bearer {token}'},
        json=payload,
    )

    assert response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY


async def test_create_missao_invalid_sit(client, token, missao_base_payload):
    """Testa que sit invalido falha."""
    payload = missao_base_payload.copy()
    payload['users'] = [missao_base_payload['users'][0].copy()]
    payload['users'][0]['sit'] = 'x'  # Invalido

    response = await client.post(
        '/cegep/missoes/',
        headers={'Authorization': f'Bearer {token}'},
        json=payload,
    )

    assert response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY


async def test_comiss_completude_by_valor_when_no_dias_cumprir(
    client, session, token, users
):
    """Cobre branch else em recalcular_cache_comiss.

    Quando dias_cumprir e None, completude e calculada
    por vals_comp / (valor_aj_ab + valor_aj_fc).
    """
    user, _ = users
    today = date.today()

    comiss = ComissFactory(
        user_id=user.id,
        status='aberto',
        data_ab=today - timedelta(days=30),
        data_fc=today + timedelta(days=60),
        dias_cumprir=None,
        valor_aj_ab=5000.00,
        valor_aj_fc=5000.00,
    )
    session.add(comiss)
    await session.commit()
    await session.refresh(comiss)

    afast_date = today + timedelta(days=5)
    regres_date = today + timedelta(days=10)

    payload = {
        'n_doc': 9020,
        'tipo_doc': 'om',
        'indenizavel': True,
        'acrec_desloc': False,
        'afast': datetime.combine(afast_date, time(8, 0)).isoformat(),
        'regres': datetime.combine(regres_date, time(18, 0)).isoformat(),
        'desc': 'Missao completude por valor',
        'obs': '',
        'tipo': 'adm',
        'pernoites': [
            {
                'acrec_desloc': False,
                'data_ini': afast_date.isoformat(),
                'data_fim': regres_date.isoformat(),
                'meia_diaria': False,
                'obs': '',
                'cidade_id': 3550308,
                'cidade': {
                    'codigo': 3550308,
                    'nome': 'Sao Paulo',
                    'uf': 'SP',
                },
            }
        ],
        'users': [_build_user_payload(user, 'c')],
        'etiquetas': [],
    }

    response = await client.post(
        '/cegep/missoes/',
        headers={'Authorization': f'Bearer {token}'},
        json=payload,
    )

    assert response.status_code == HTTPStatus.OK

    await session.refresh(comiss)
    assert comiss.cache_calc is not None
    assert 'completude' in comiss.cache_calc
    assert comiss.cache_calc['completude'] >= 0


async def test_conflito_com_outra_org_nao_revela_documento(
    client, token, missao_outra_org, users
):
    """Conflito cross-org e detectado, mas sem vazar o documento alheio.

    O militar e universal: uma missao de outra unidade no mesmo periodo
    tem de barrar o cadastro. O que a mensagem NAO pode conter e o
    tipo_doc/n_doc da outra unidade — apenas a sigla da organizacao, para
    quem esta cadastrando saber a quem recorrer.
    """
    user, _ = users
    today = date.today()

    payload = {
        'n_doc': 8002,
        'tipo_doc': 'om',
        'indenizavel': True,
        'acrec_desloc': False,
        'afast': datetime.combine(
            today + timedelta(days=12), time(8, 0)
        ).isoformat(),
        'regres': datetime.combine(
            today + timedelta(days=18), time(18, 0)
        ).isoformat(),
        'desc': 'Missao que colide com a outra unidade',
        'obs': '',
        'tipo': 'adm',
        'pernoites': [
            {
                'acrec_desloc': False,
                'data_ini': (today + timedelta(days=12)).isoformat(),
                'data_fim': (today + timedelta(days=18)).isoformat(),
                'meia_diaria': False,
                'obs': '',
                'cidade_id': 3550308,
                'cidade': {
                    'codigo': 3550308,
                    'nome': 'Sao Paulo',
                    'uf': 'SP',
                },
            }
        ],
        'users': [_build_user_payload(user, 'd')],
        'etiquetas': [],
    }

    response = await client.post(
        '/cegep/missoes/',
        headers={'Authorization': f'Bearer {token}'},
        json=payload,
    )

    assert response.status_code == HTTPStatus.BAD_REQUEST
    msg = response.json()['message']

    # o conflito e detectado
    assert 'sobreposição' in msg.lower()
    # ...mas o documento da outra unidade nao aparece
    assert '7777' not in msg
    # ...e a organizacao responsavel e identificada
    assert '1GT' in msg.upper()


async def test_conflito_na_propria_org_mantem_o_documento(
    client, token, missao_existente, users
):
    """Na mesma unidade nao ha o que esconder: o documento continua.

    Contraponto do teste acima — a protecao cross-org nao pode custar a
    informacao util no caso normal, que e o do dia a dia.
    """
    user, _ = users
    today = date.today()

    payload = {
        'n_doc': 8003,
        'tipo_doc': 'om',
        'indenizavel': True,
        'acrec_desloc': False,
        'afast': datetime.combine(
            today + timedelta(days=12), time(8, 0)
        ).isoformat(),
        'regres': datetime.combine(
            today + timedelta(days=18), time(18, 0)
        ).isoformat(),
        'desc': 'Missao que colide na propria unidade',
        'obs': '',
        'tipo': 'adm',
        'pernoites': [
            {
                'acrec_desloc': False,
                'data_ini': (today + timedelta(days=12)).isoformat(),
                'data_fim': (today + timedelta(days=18)).isoformat(),
                'meia_diaria': False,
                'obs': '',
                'cidade_id': 3550308,
                'cidade': {
                    'codigo': 3550308,
                    'nome': 'Sao Paulo',
                    'uf': 'SP',
                },
            }
        ],
        'users': [_build_user_payload(user, 'd')],
        'etiquetas': [],
    }

    response = await client.post(
        '/cegep/missoes/',
        headers={'Authorization': f'Bearer {token}'},
        json=payload,
    )

    assert response.status_code == HTTPStatus.BAD_REQUEST
    msg = response.json()['message']
    assert 'sobreposição' in msg.lower()
    assert '1001' in msg


def _payload_desloc(user, sit, n_doc, today):
    """Missao de 5 dias, com acrescimo na missao e no pernoite."""
    return {
        'n_doc': n_doc,
        'tipo_doc': 'om',
        'indenizavel': True,
        'acrec_desloc': True,
        'afast': datetime.combine(
            today + timedelta(days=80), time(8, 0)
        ).isoformat(),
        'regres': datetime.combine(
            today + timedelta(days=85), time(18, 0)
        ).isoformat(),
        'desc': f'Missao desloc sit {sit}',
        'obs': '',
        'tipo': 'adm',
        'pernoites': [
            {
                'acrec_desloc': True,
                'data_ini': (today + timedelta(days=80)).isoformat(),
                'data_fim': (today + timedelta(days=85)).isoformat(),
                'meia_diaria': False,
                'obs': '',
                'cidade_id': 3550308,
                'cidade': {
                    'codigo': 3550308,
                    'nome': 'Sao Paulo',
                    'uf': 'SP',
                },
            }
        ],
        'users': [_build_user_payload(user, sit)],
        'etiquetas': [],
    }


async def test_grat_rep_nao_recebe_acrescimo_de_deslocamento(
    client, session, token, users
):
    """Grat. representacao (2% do soldo, sem diaria) nao leva os R$ 95.

    O acrescimo POR PERNOITE ja era pulado para sit='g' no calculo; o
    acrescimo DA MISSAO era somado a todas as combinacoes, inclusive 'g'.
    As duas pontas agora concordam: 'g' nao recebe nenhum dos dois.
    """
    user, _ = users
    today = date.today()

    response = await client.post(
        '/cegep/missoes/',
        headers={'Authorization': f'Bearer {token}'},
        json=_payload_desloc(user, 'g', 9101, today),
    )
    assert response.status_code == HTTPStatus.OK

    db_missao = await session.scalar(
        select(FragMis).where(FragMis.n_doc == '9101')
    )
    cache = CacheMissaoV2.model_validate(db_missao.custos)
    chave = chave_combinacao(user.p_g, 'g')

    total_g = cache.totais[chave]
    soma_pernoites = sum(
        (p.combinacoes[chave].subtotal for p in cache.pernoites.values()),
        Decimal(0),
    )

    # o total do militar em 'g' e exatamente a soma dos pernoites:
    # nenhum acrescimo de deslocamento entrou por cima
    assert total_g.acrescimo_missao == 0
    assert total_g.total == soma_pernoites


async def test_diaria_continua_recebendo_o_acrescimo_da_missao(
    client, session, token, users
):
    """Contraponto: em 'd' os R$ 95 da missao continuam somados uma vez."""
    user, _ = users
    today = date.today()

    response = await client.post(
        '/cegep/missoes/',
        headers={'Authorization': f'Bearer {token}'},
        json=_payload_desloc(user, 'd', 9102, today),
    )
    assert response.status_code == HTTPStatus.OK

    db_missao = await session.scalar(
        select(FragMis).where(FragMis.n_doc == '9102')
    )
    cache = CacheMissaoV2.model_validate(db_missao.custos)
    chave = chave_combinacao(user.p_g, 'd')

    total_d = cache.totais[chave]
    soma_pernoites = sum(
        (p.combinacoes[chave].subtotal for p in cache.pernoites.values()),
        Decimal(0),
    )

    assert total_d.acrescimo_missao == Decimal('95.00')
    assert total_d.total == soma_pernoites + Decimal('95.00')
