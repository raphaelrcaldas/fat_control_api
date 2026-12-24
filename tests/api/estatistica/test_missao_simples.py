"""CRUD simples de `/estatistica/missao/{id}` (sem `with-etapas`).

O gate (403 sem permissão) está em `test_gates.py`; aqui ficam o caminho
feliz, o 404, o escopo por organização (o gate autoriza a ação, não o alvo)
e a recusa de excluir missão que ainda tem etapa.
"""

from datetime import date, time
from http import HTTPStatus

import pytest
from sqlalchemy import select

from fcontrol_api.models.estatistica.etapa import Etapa, Missao
from fcontrol_api.models.shared.aeronaves import Aeronave

pytestmark = pytest.mark.anyio

URL = '/estatistica/missao/'
INEXISTENTE = 32000
# `Missao.id` é SmallInteger: fora de 1..32767 não pode chegar ao banco.
FORA_DA_FAIXA = (0, 32768, 999999)


def _auth(token):
    return {'Authorization': f'Bearer {token}'}


async def _mk_missao(session, *, uae='11gt', titulo='MISSAO', obs='obs'):
    missao = Missao(titulo=titulo, obs=obs, uae=uae)
    session.add(missao)
    await session.commit()
    await session.refresh(missao)
    return missao


async def _mk_etapa(session, missao_id):
    session.add(Aeronave(matricula='2850', active=True, sit='DI', obs=None))
    await session.flush()
    etapa = Etapa(
        missao_id=missao_id,
        obs=None,
        data=date(2025, 3, 10),
        origem='SBGL',
        destino='SBBR',
        dep=time(10, 0),
        arr=time(11, 0),
        anv='2850',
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
    session.add(etapa)
    await session.commit()
    await session.refresh(etapa)
    return etapa


# ============ GET /{id} ============


async def test_get_missao_com_etapas(client, session, token):
    missao = await _mk_missao(session, titulo='ALFA', obs='detalhe')
    etapa = await _mk_etapa(session, missao.id)

    response = await client.get(f'{URL}{missao.id}', headers=_auth(token))

    assert response.status_code == HTTPStatus.OK
    data = response.json()['data']
    assert data['id'] == missao.id
    assert data['titulo'] == 'ALFA'
    assert data['obs'] == 'detalhe'
    assert data['is_simulador'] is False
    (e,) = data['etapas']
    assert e['id'] == etapa.id
    assert e['origem'] == 'SBGL'
    assert e['destino'] == 'SBBR'
    assert e['tripulantes'] == []
    assert e['oi_etapas'] == []


async def test_get_missao_sem_etapas(client, session, token):
    missao = await _mk_missao(session)

    response = await client.get(f'{URL}{missao.id}', headers=_auth(token))

    assert response.status_code == HTTPStatus.OK
    assert response.json()['data']['etapas'] == []


async def test_get_missao_inexistente_404(client, token):
    response = await client.get(f'{URL}{INEXISTENTE}', headers=_auth(token))

    assert response.status_code == HTTPStatus.NOT_FOUND
    assert response.json()['message'] == 'Missão não encontrada'


async def test_get_missao_de_outra_org_404(client, session, token):
    alheia = await _mk_missao(session, uae='1gt')

    response = await client.get(f'{URL}{alheia.id}', headers=_auth(token))

    assert response.status_code == HTTPStatus.NOT_FOUND
    assert response.json()['message'] == 'Missão não encontrada'


async def test_get_missao_sem_token_401(client, session):
    missao = await _mk_missao(session)

    response = await client.get(f'{URL}{missao.id}')

    assert response.status_code == HTTPStatus.UNAUTHORIZED


# ============ POST / ============


async def test_create_missao_na_org_ativa(client, session, token):
    response = await client.post(
        URL,
        headers=_auth(token),
        json={'titulo': 'NOVA', 'obs': 'nota', 'is_simulador': True},
    )

    assert response.status_code == HTTPStatus.CREATED
    body = response.json()
    assert body['message'] == 'Missão criada com sucesso'
    assert body['data']['titulo'] == 'NOVA'
    assert body['data']['obs'] == 'nota'
    assert body['data']['is_simulador'] is True
    db = await session.get(Missao, body['data']['id'])
    assert db.uae == '11gt'
    assert db.is_simulador is True


async def test_create_missao_sem_campos_usa_defaults(client, session, token):
    response = await client.post(URL, headers=_auth(token), json={})

    assert response.status_code == HTTPStatus.CREATED
    data = response.json()['data']
    assert data['titulo'] is None
    assert data['obs'] is None
    assert data['is_simulador'] is False


async def test_create_missao_payload_invalido_422(client, token):
    response = await client.post(
        URL, headers=_auth(token), json={'is_simulador': 'talvez'}
    )

    assert response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY


async def test_create_missao_sem_org_ativa_400(client, token_sistema):
    response = await client.post(
        URL, headers=_auth(token_sistema), json={'titulo': 'X'}
    )

    assert response.status_code == HTTPStatus.BAD_REQUEST


# ============ PUT /{id} ============


async def test_update_missao_titulo_e_obs(client, session, token):
    missao = await _mk_missao(session, titulo='ANTES', obs='antes')

    response = await client.put(
        f'{URL}{missao.id}',
        headers=_auth(token),
        json={'titulo': 'DEPOIS', 'obs': 'depois'},
    )

    assert response.status_code == HTTPStatus.OK
    body = response.json()
    assert body['message'] == 'Missão atualizada com sucesso'
    assert body['data']['titulo'] == 'DEPOIS'
    assert body['data']['obs'] == 'depois'
    await session.refresh(missao)
    assert (missao.titulo, missao.obs) == ('DEPOIS', 'depois')


async def test_update_missao_parcial_preserva_o_resto(client, session, token):
    missao = await _mk_missao(session, titulo='ANTES', obs='mantida')

    response = await client.put(
        f'{URL}{missao.id}', headers=_auth(token), json={'titulo': 'NOVO'}
    )

    assert response.status_code == HTTPStatus.OK
    data = response.json()['data']
    assert data['titulo'] == 'NOVO'
    assert data['obs'] == 'mantida'


async def test_update_missao_nao_troca_is_simulador(client, session, token):
    missao = await _mk_missao(session)

    response = await client.put(
        f'{URL}{missao.id}',
        headers=_auth(token),
        json={'titulo': 'X', 'is_simulador': True},
    )

    assert response.status_code == HTTPStatus.OK
    assert response.json()['data']['is_simulador'] is False
    await session.refresh(missao)
    assert missao.is_simulador is False


async def test_update_missao_inexistente_404(client, token):
    response = await client.put(
        f'{URL}{INEXISTENTE}', headers=_auth(token), json={'titulo': 'X'}
    )

    assert response.status_code == HTTPStatus.NOT_FOUND
    assert response.json()['message'] == 'Missão não encontrada'


async def test_update_missao_de_outra_org_404_e_preserva(
    client, session, token
):
    alheia = await _mk_missao(session, uae='1gt', titulo='ALHEIA')

    response = await client.put(
        f'{URL}{alheia.id}', headers=_auth(token), json={'titulo': 'INVADIDA'}
    )

    assert response.status_code == HTTPStatus.NOT_FOUND
    await session.refresh(alheia)
    assert alheia.titulo == 'ALHEIA'


# ============ DELETE /{id} ============


async def test_delete_missao_sem_etapas(client, session, token):
    missao = await _mk_missao(session)
    missao_id = missao.id

    response = await client.delete(f'{URL}{missao_id}', headers=_auth(token))

    assert response.status_code == HTTPStatus.OK
    assert response.json()['message'] == 'Missão excluída com sucesso'
    session.expire_all()
    assert await session.get(Missao, missao_id) is None


async def test_delete_missao_com_etapas_409_e_preserva(client, session, token):
    missao = await _mk_missao(session)
    missao_id = missao.id
    await _mk_etapa(session, missao_id)

    response = await client.delete(f'{URL}{missao_id}', headers=_auth(token))

    assert response.status_code == HTTPStatus.CONFLICT
    assert (
        response.json()['message']
        == 'Não é possível excluir missão com etapas vinculadas'
    )
    session.expire_all()
    assert await session.get(Missao, missao_id) is not None
    etapas = await session.scalars(
        select(Etapa.id).where(Etapa.missao_id == missao_id)
    )
    assert len(list(etapas)) == 1


async def test_delete_missao_inexistente_404(client, token):
    response = await client.delete(f'{URL}{INEXISTENTE}', headers=_auth(token))

    assert response.status_code == HTTPStatus.NOT_FOUND
    assert response.json()['message'] == 'Missão não encontrada'


async def test_delete_missao_de_outra_org_404_e_preserva(
    client, session, token
):
    alheia = await _mk_missao(session, uae='1gt')
    alheia_id = alheia.id

    response = await client.delete(f'{URL}{alheia_id}', headers=_auth(token))

    assert response.status_code == HTTPStatus.NOT_FOUND
    session.expire_all()
    assert await session.get(Missao, alheia_id) is not None


# ============ id fora da faixa da coluna ============


@pytest.mark.parametrize('missao_id', FORA_DA_FAIXA)
@pytest.mark.parametrize(
    ('metodo', 'sufixo', 'corpo'),
    [
        ('get', '', None),
        ('put', '', {'titulo': 'X'}),
        ('put', '/with-etapas', {'titulo': 'X'}),
        ('delete', '', None),
        ('delete', '/com-etapas', None),
    ],
)
async def test_missao_id_fora_da_faixa_404(
    client, token, metodo, sufixo, corpo, missao_id
):
    kwargs = {'headers': _auth(token)}
    if corpo is not None:
        kwargs['json'] = corpo

    response = await getattr(client, metodo)(
        f'{URL}{missao_id}{sufixo}', **kwargs
    )

    assert response.status_code == HTTPStatus.NOT_FOUND
    assert response.json()['message'] == 'Missão não encontrada'
    assert response.json()['path'] == f'{URL}{missao_id}{sufixo}'
