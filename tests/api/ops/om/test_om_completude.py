"""
Regras de completude e de aeronave no POST/PUT /ops/om.

Uma ordem aprovada nunca fica incompleta: descrição, etapa e, quando a
unidade opera a função, piloto, mecânico e loadmaster. Rascunho e
cancelamento não são cobrados. A matrícula precisa existir em qualquer
status.
"""

from http import HTTPStatus

import pytest
from sqlalchemy import func, select, update

from fcontrol_api.models.security.logs import UserActionLog
from fcontrol_api.models.shared.funcoes import FuncaoUae
from fcontrol_api.models.shared.om import (
    OrdemEtapa,
    OrdemMissao,
    OrdemTripulacao,
)
from tests.factories import OrdemMissaoFactory

pytestmark = pytest.mark.anyio

URL = '/ops/om/'

SEM_TIPO = 'Descrição da missão é obrigatória'
SEM_ETAPA = 'Pelo menos uma etapa é obrigatória'
SEM_PIL = 'Pelo menos 1 Piloto é obrigatório'
SEM_MC = 'Pelo menos 1 Mecânico é obrigatório'
SEM_LM = 'Pelo menos 1 Loadmaster é obrigatório'
SEM_ANV = 'Selecione uma aeronave cadastrada'

# (chave do corpo, valor, mensagem). Em `tripulacao`, o valor é o par
# (função, ids): `None` no lugar dos ids remove a chave do mapa.
FALTAS = [
    ('tipo', '', SEM_TIPO),
    ('tipo', '   ', SEM_TIPO),
    ('etapas', [], SEM_ETAPA),
    ('etapas', None, SEM_ETAPA),
    ('tripulacao', None, f'{SEM_PIL}; {SEM_MC}; {SEM_LM}'),
    ('tripulacao', ('pil', []), SEM_PIL),
    ('tripulacao', ('pil', None), SEM_PIL),
    ('tripulacao', ('mc', []), SEM_MC),
    ('tripulacao', ('lm', None), SEM_LM),
]


def _auth(token):
    return {'Authorization': f'Bearer {token}'}


def _corpo(chave, valor, tripulacao):
    if chave == 'tripulacao' and valor is not None:
        funcao, ids = valor
        valor = {f: i for f, i in tripulacao.items() if f != funcao}
        if ids is not None:
            valor[funcao] = ids
    return {chave: valor}


@pytest.fixture
def criar_om(session, users):
    """OM da '11gt' gravada direto, sem etapa nem tripulação."""

    async def _criar(**kwargs):
        ordem = OrdemMissaoFactory(created_by=users[0].id, **kwargs)
        session.add(ordem)
        await session.commit()
        await session.refresh(ordem)
        return ordem

    return _criar


async def _estado(session, ordem_id):
    """O que uma recusa não pode alterar."""
    campos = await session.execute(
        select(
            OrdemMissao.status,
            OrdemMissao.numero,
            OrdemMissao.tipo,
            OrdemMissao.matricula_anv,
        ).where(OrdemMissao.id == ordem_id)
    )
    contagens = [
        await session.scalar(
            select(func.count())
            .select_from(model)
            .where(model.ordem_id == ordem_id)
        )
        for model in (OrdemEtapa, OrdemTripulacao)
    ]
    logs = await session.scalar(
        select(func.count()).select_from(UserActionLog)
    )
    return (*campos.one(), *contagens, logs)


@pytest.mark.parametrize(('chave', 'valor', 'mensagem'), FALTAS)
@pytest.mark.parametrize('status', ['rascunho', 'aprovada'])
async def test_aprovada_nao_fica_incompleta(
    client,
    session,
    token,
    criar_om,
    completar_om,
    tripulacao_minima,
    status,
    chave,
    valor,
    mensagem,
):
    """Vale ao aprovar um rascunho e ao editar uma já aprovada."""
    ordem = await criar_om(
        status=status,
        numero='auto' if status == 'rascunho' else '001',
        esf_aer=600,
    )
    await completar_om(ordem)
    antes = await _estado(session, ordem.id)

    response = await client.put(
        f'{URL}{ordem.id}',
        json={'status': 'aprovada', **_corpo(chave, valor, tripulacao_minima)},
        headers=_auth(token),
    )

    assert response.status_code == HTTPStatus.BAD_REQUEST
    assert response.json()['message'] == mensagem
    assert await _estado(session, ordem.id) == antes


async def test_aprovar_so_com_status_considera_o_gravado(
    client, session, token, criar_om
):
    ordem = await criar_om(status='rascunho', numero='auto', tipo='')
    antes = await _estado(session, ordem.id)

    response = await client.put(
        f'{URL}{ordem.id}',
        json={'status': 'aprovada'},
        headers=_auth(token),
    )

    assert response.status_code == HTTPStatus.BAD_REQUEST
    assert response.json()['message'] == '; '.join([
        SEM_TIPO,
        SEM_ETAPA,
        SEM_PIL,
        SEM_MC,
        SEM_LM,
    ])
    assert await _estado(session, ordem.id) == antes


@pytest.mark.parametrize('corpo', [{'doc_ref': 'OS 1'}, {'tipo': None}])
async def test_put_parcial_de_aprovada_completa(
    client, token, criar_om, completar_om, corpo
):
    ordem = await criar_om(status='aprovada', numero='001', esf_aer=600)
    await completar_om(ordem)

    response = await client.put(
        f'{URL}{ordem.id}', json=corpo, headers=_auth(token)
    )

    assert response.status_code == HTTPStatus.OK


async def test_funcao_nao_operada_nao_e_exigida(
    client, session, token, criar_om, completar_om, tripulacao_minima
):
    """Função desativada na unidade sai dos obrigatórios."""
    await session.execute(
        update(FuncaoUae)
        .where(FuncaoUae.uae == '11gt', FuncaoUae.func_cod == 'lm')
        .values(active=False)
    )
    ordem = await criar_om(status='rascunho', numero='auto', esf_aer=600)
    await completar_om(ordem)
    del tripulacao_minima['lm']

    response = await client.put(
        f'{URL}{ordem.id}',
        json={'status': 'aprovada', 'tripulacao': tripulacao_minima},
        headers=_auth(token),
    )

    assert response.status_code == HTTPStatus.OK


async def test_cancelar_incompleta_continua_permitido(client, token, criar_om):
    ordem = await criar_om(status='aprovada', numero='001', tipo='')

    response = await client.put(
        f'{URL}{ordem.id}',
        json={'status': 'cancelada'},
        headers=_auth(token),
    )

    assert response.status_code == HTTPStatus.OK


def _payload(**kwargs):
    return {
        'matricula_anv': '2850',
        'tipo': '',
        'projeto': 'KC-390',
        'status': 'rascunho',
        **kwargs,
    }


async def test_rascunho_incompleto_continua_salvando(client, token):
    criada = await client.post(URL, json=_payload(), headers=_auth(token))
    assert criada.status_code == HTTPStatus.CREATED

    response = await client.put(
        f'{URL}{criada.json()["data"]["id"]}',
        json={'tipo': '  ', 'etapas': [], 'tripulacao': None},
        headers=_auth(token),
    )
    assert response.status_code == HTTPStatus.OK


@pytest.mark.parametrize('matricula', ['', '9999'])
async def test_post_aeronave_invalida(client, session, token, matricula):
    response = await client.post(
        URL,
        json=_payload(matricula_anv=matricula),
        headers=_auth(token),
    )

    assert response.status_code == HTTPStatus.BAD_REQUEST
    assert response.json()['message'] == SEM_ANV
    for model in (OrdemMissao, UserActionLog):
        total = await session.scalar(select(func.count()).select_from(model))
        assert total == 0


@pytest.mark.parametrize('matricula', ['', '9999'])
@pytest.mark.parametrize('status', ['rascunho', 'aprovada'])
async def test_put_aeronave_invalida(
    client, session, token, criar_om, completar_om, status, matricula
):
    ordem = await criar_om(status=status, numero='001', esf_aer=600)
    await completar_om(ordem)
    antes = await _estado(session, ordem.id)

    response = await client.put(
        f'{URL}{ordem.id}',
        json={'matricula_anv': matricula},
        headers=_auth(token),
    )

    assert response.status_code == HTTPStatus.BAD_REQUEST
    assert response.json()['message'] == SEM_ANV
    assert await _estado(session, ordem.id) == antes


SEM_NUMERO = 'Número da OM é obrigatório'


@pytest.mark.parametrize('numero', ['', '   ', 'auto'])
async def test_aprovada_nao_perde_o_numero(
    client, session, token, criar_om, completar_om, numero
):
    ordem = await criar_om(status='aprovada', numero='001')
    await completar_om(ordem)
    antes = await _estado(session, ordem.id)

    response = await client.put(
        f'{URL}{ordem.id}',
        json={'numero': numero, 'tipo': ''},
        headers=_auth(token),
    )

    assert response.status_code == HTTPStatus.BAD_REQUEST
    assert response.json()['message'] == f'{SEM_NUMERO}; {SEM_TIPO}'
    assert await _estado(session, ordem.id) == antes


@pytest.mark.parametrize('corpo', [{'doc_ref': 'OS 1'}, {'numero': None}])
async def test_aprovada_sem_numero_no_corpo_mantem_o_gravado(
    client, token, criar_om, completar_om, corpo
):
    ordem = await criar_om(status='aprovada', numero='001')
    await completar_om(ordem)

    response = await client.put(
        f'{URL}{ordem.id}', json=corpo, headers=_auth(token)
    )

    assert response.status_code == HTTPStatus.OK
    assert response.json()['data']['numero'] == '001'


@pytest.mark.parametrize('gravado', ['', 'auto'])
@pytest.mark.parametrize('corpo', [{'doc_ref': 'OS 1'}, {'numero': None}])
async def test_aprovada_ja_sem_numero_exige_informar(
    client, session, token, criar_om, completar_om, gravado, corpo
):
    ordem = await criar_om(status='aprovada', numero=gravado)
    await completar_om(ordem)
    antes = await _estado(session, ordem.id)

    response = await client.put(
        f'{URL}{ordem.id}', json=corpo, headers=_auth(token)
    )

    assert response.status_code == HTTPStatus.BAD_REQUEST
    assert response.json()['message'] == SEM_NUMERO
    assert await _estado(session, ordem.id) == antes


@pytest.mark.parametrize('numero', ['', '   ', 'auto'])
async def test_aprovar_rascunho_sem_numero_emite(
    client, token, criar_om, completar_om, numero
):
    ordem = await criar_om(status='rascunho', numero='auto')
    await completar_om(ordem)

    response = await client.put(
        f'{URL}{ordem.id}',
        json={'status': 'aprovada', 'numero': numero},
        headers=_auth(token),
    )

    assert response.status_code == HTTPStatus.OK
    assert response.json()['data']['numero'] == '001'
