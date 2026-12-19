"""Testes de `PATCH /ops/trips/{id}` (atualização parcial de tripulante).

A regra "data_op obrigatória quando oper != 'al'" usa o valor efetivo
(body mesclado ao persistido); trigrama, função e projeto são validados só
quando vêm no body; e só o que de fato mudou entra no log de auditoria. A
recusa de função não operada está em `tests/api/funcoes/test_trip_func_scope`.
"""

import json
from datetime import date
from http import HTTPStatus

import pytest
from sqlalchemy import select

from fcontrol_api.models.security.logs import UserActionLog
from tests.factories import TripFactory

pytestmark = pytest.mark.anyio

RESOURCE = 'ops.tripulantes'


def _auth(token):
    return {'Authorization': f'Bearer {token}'}


async def _mk_trip(session, user, **campos):
    padrao = {
        'trig': 'AAA',
        'active': True,
        'func': 'pil',
        'oper': 'op',
        'proj': 'kc-390',
        'data_op': date(2020, 1, 15),
    }
    trip = TripFactory(user_id=user.id, **{**padrao, **campos})
    session.add(trip)
    await session.commit()
    await session.refresh(trip)
    return trip


async def _logs(session, trip_id):
    return list(
        await session.scalars(
            select(UserActionLog)
            .where(
                UserActionLog.resource == RESOURCE,
                UserActionLog.resource_id == trip_id,
                UserActionLog.action == 'patch',
            )
            .order_by(UserActionLog.id)
        )
    )


async def test_patch_trip_parcial_so_muda_o_enviado(
    client, session, users, token
):
    user, _ = users
    trip = await _mk_trip(session, user)

    response = await client.patch(
        f'/ops/trips/{trip.id}', headers=_auth(token), json={'trig': 'xyz'}
    )

    assert response.status_code == HTTPStatus.OK
    body = response.json()
    assert body['message'] == 'Tripulante atualizado com sucesso'
    assert body['data']['trig'] == 'XYZ'
    assert body['data']['func'] == 'pil'
    assert body['data']['oper'] == 'op'
    assert body['data']['data_op'] == '2020-01-15'
    await session.refresh(trip)
    assert (trip.trig, trip.func, trip.proj, trip.active) == (
        'XYZ',
        'pil',
        'kc-390',
        True,
    )


async def test_patch_trip_desativa(client, session, users, token):
    user, _ = users
    trip = await _mk_trip(session, user)

    response = await client.patch(
        f'/ops/trips/{trip.id}', headers=_auth(token), json={'active': False}
    )

    assert response.status_code == HTTPStatus.OK
    assert response.json()['data']['active'] is False
    await session.refresh(trip)
    assert trip.active is False


async def test_patch_trip_loga_so_o_que_mudou(client, session, users, token):
    user, _ = users
    trip = await _mk_trip(session, user)

    await client.patch(
        f'/ops/trips/{trip.id}',
        headers=_auth(token),
        json={'trig': 'xyz', 'func': 'pil', 'data_op': '2021-02-03'},
    )

    (log,) = await _logs(session, trip.id)
    assert log.user_id == user.id
    assert json.loads(log.before) == {'trig': 'AAA', 'data_op': '2020-01-15'}
    assert json.loads(log.after) == {'trig': 'XYZ', 'data_op': '2021-02-03'}


async def test_patch_trip_com_valores_iguais_nao_loga(
    client, session, users, token
):
    user, _ = users
    trip = await _mk_trip(session, user)

    response = await client.patch(
        f'/ops/trips/{trip.id}',
        headers=_auth(token),
        json={'trig': 'aaa', 'func': 'pil', 'active': True},
    )

    assert response.status_code == HTTPStatus.OK
    assert await _logs(session, trip.id) == []


async def test_patch_trip_body_vazio_nao_muda_nada(
    client, session, users, token
):
    user, _ = users
    trip = await _mk_trip(session, user)

    response = await client.patch(
        f'/ops/trips/{trip.id}', headers=_auth(token), json={}
    )

    assert response.status_code == HTTPStatus.OK
    assert response.json()['data']['trig'] == 'AAA'
    assert await _logs(session, trip.id) == []


async def test_patch_trip_aceita_projeto_da_org(client, session, users, token):
    user, _ = users
    trip = await _mk_trip(session, user)

    response = await client.patch(
        f'/ops/trips/{trip.id}', headers=_auth(token), json={'proj': 'kc-390'}
    )

    assert response.status_code == HTTPStatus.OK
    assert response.json()['data']['proj'] == 'kc-390'


# ============ data_op obrigatória (valor efetivo) ============


async def test_patch_trip_oper_para_nao_aluno_sem_data_op_400(
    client, session, users, token
):
    user, _ = users
    aluno = await _mk_trip(session, user, oper='al', data_op=None)

    response = await client.patch(
        f'/ops/trips/{aluno.id}', headers=_auth(token), json={'oper': 'op'}
    )

    assert response.status_code == HTTPStatus.BAD_REQUEST
    assert (
        response.json()['message']
        == 'Data operacional é obrigatória para não-alunos'
    )
    await session.refresh(aluno)
    assert aluno.oper == 'al'


async def test_patch_trip_oper_para_nao_aluno_com_data_op_ok(
    client, session, users, token
):
    user, _ = users
    aluno = await _mk_trip(session, user, oper='al', data_op=None)

    response = await client.patch(
        f'/ops/trips/{aluno.id}',
        headers=_auth(token),
        json={'oper': 'op', 'data_op': '2024-05-06'},
    )

    assert response.status_code == HTTPStatus.OK
    assert response.json()['data']['oper'] == 'op'
    assert response.json()['data']['data_op'] == '2024-05-06'


async def test_patch_trip_oper_para_aluno_dispensa_data_op(
    client, session, users, token
):
    user, _ = users
    trip = await _mk_trip(session, user)

    response = await client.patch(
        f'/ops/trips/{trip.id}',
        headers=_auth(token),
        json={'oper': 'al', 'data_op': None},
    )

    assert response.status_code == HTTPStatus.OK
    assert response.json()['data']['oper'] == 'al'
    assert response.json()['data']['data_op'] is None


# ============ trigrama, função, projeto ============


async def test_patch_trip_trigrama_repetido_na_org_400(
    client, session, users, token
):
    user, other = users
    trip = await _mk_trip(session, user, trig='AAA')
    await _mk_trip(session, other, trig='BBB')

    response = await client.patch(
        f'/ops/trips/{trip.id}', headers=_auth(token), json={'trig': 'bbb'}
    )

    assert response.status_code == HTTPStatus.BAD_REQUEST
    assert response.json()['message'] == 'Trigrama já registrado'
    await session.refresh(trip)
    assert trip.trig == 'AAA'


async def test_patch_trip_trigrama_igual_ao_de_outra_org_ok(
    client, session, users, token
):
    user, other = users
    trip = await _mk_trip(session, user, trig='AAA')
    await _mk_trip(session, other, trig='BBB', uae='1gt', proj='c-130')

    response = await client.patch(
        f'/ops/trips/{trip.id}', headers=_auth(token), json={'trig': 'bbb'}
    )

    assert response.status_code == HTTPStatus.OK
    assert response.json()['data']['trig'] == 'BBB'


async def test_patch_trip_funcao_desconhecida_400(
    client, session, users, token
):
    user, _ = users
    trip = await _mk_trip(session, user)

    response = await client.patch(
        f'/ops/trips/{trip.id}', headers=_auth(token), json={'func': 'zz'}
    )

    assert response.status_code == HTTPStatus.BAD_REQUEST
    assert response.json()['message'] == 'Função não operada pela organização'
    await session.refresh(trip)
    assert trip.func == 'pil'


async def test_patch_trip_projeto_de_outra_org_400(
    client, session, users, token
):
    user, _ = users
    trip = await _mk_trip(session, user)

    response = await client.patch(
        f'/ops/trips/{trip.id}', headers=_auth(token), json={'proj': 'c-130'}
    )

    assert response.status_code == HTTPStatus.BAD_REQUEST
    assert (
        response.json()['message']
        == 'Projeto não disponível para a organização'
    )
    await session.refresh(trip)
    assert trip.proj == 'kc-390'


async def test_patch_trip_projeto_de_simulador_400(
    client, session, users, token
):
    """'sim kc-390' é operado pela '11gt', mas é projeto de simulador."""
    user, _ = users
    trip = await _mk_trip(session, user)

    response = await client.patch(
        f'/ops/trips/{trip.id}',
        headers=_auth(token),
        json={'proj': 'sim kc-390'},
    )

    assert response.status_code == HTTPStatus.BAD_REQUEST
    assert (
        response.json()['message']
        == 'Projeto de simulador não pode ser atribuído a tripulante'
    )
    await session.refresh(trip)
    assert trip.proj == 'kc-390'


@pytest.mark.parametrize(
    'corpo',
    [
        {'trig': 'ab'},
        {'trig': 'abcd'},
        {'trig': 'a1c'},
        {'func': 'x'},
        {'oper': 'xx'},
        {'data_op': 'ontem'},
    ],
)
async def test_patch_trip_payload_invalido_422(
    client, session, users, token, corpo
):
    user, _ = users
    trip = await _mk_trip(session, user)

    response = await client.patch(
        f'/ops/trips/{trip.id}', headers=_auth(token), json=corpo
    )

    assert response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY


# ============ 404, escopo e gate ============


async def test_patch_trip_inexistente_404(client, token):
    response = await client.patch(
        '/ops/trips/999999', headers=_auth(token), json={'trig': 'xyz'}
    )

    assert response.status_code == HTTPStatus.NOT_FOUND
    assert response.json()['message'] == 'Tripulante não encontrado'


async def test_patch_trip_de_outra_org_404_e_preserva(
    client, session, users, token
):
    _, other = users
    alheio = await _mk_trip(
        session, other, trig='ZZZ', uae='1gt', proj='c-130'
    )

    response = await client.patch(
        f'/ops/trips/{alheio.id}', headers=_auth(token), json={'trig': 'xyz'}
    )

    assert response.status_code == HTTPStatus.NOT_FOUND
    assert response.json()['message'] == 'Tripulante não encontrado'
    await session.refresh(alheio)
    assert alheio.trig == 'ZZZ'


async def test_patch_trip_sem_permissao_403_e_preserva(
    client, session, users, token_sem_perm
):
    user, _ = users
    trip = await _mk_trip(session, user)

    response = await client.patch(
        f'/ops/trips/{trip.id}',
        headers=_auth(token_sem_perm),
        json={'trig': 'xyz'},
    )

    assert response.status_code == HTTPStatus.FORBIDDEN
    await session.refresh(trip)
    assert trip.trig == 'AAA'


async def test_patch_trip_sem_token_401(client, session, users):
    user, _ = users
    trip = await _mk_trip(session, user)

    response = await client.patch(f'/ops/trips/{trip.id}', json={'trig': 'x'})

    assert response.status_code == HTTPStatus.UNAUTHORIZED


async def test_patch_trip_sem_org_ativa_400(
    client, session, users, token_sistema
):
    user, _ = users
    trip = await _mk_trip(session, user)

    response = await client.patch(
        f'/ops/trips/{trip.id}',
        headers=_auth(token_sistema),
        json={'trig': 'xyz'},
    )

    assert response.status_code == HTTPStatus.BAD_REQUEST
