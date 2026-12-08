"""Escrita e listagem de passaportes (`/inteligencia/passaportes`).

Completa `test_passaportes_imagem.py` (upload/delete de imagem) e
`test_passaportes_scope.py` (isolamento cross-org) com o que faltava: filtros
da listagem, leitura por usuário (dono × terceiro), upsert (`PUT /{trip_id}`),
remoção do registro (`DELETE /{trip_id}`) e limpeza de órfãos com o bucket.
O storage é o `FakeStorage` do arquivo de imagem.
"""

from http import HTTPStatus

import pytest

from fcontrol_api.models.inteligencia.passaportes import Passaporte
from fcontrol_api.routers.inteligencia import passaportes as router_mod
from tests.api.inteligencia.test_passaportes_imagem import (
    BUCKET,
    IMG_RESOURCE,
    FakeStorage,
    _auth,
    _mk_trip,
    _registro,
)
from tests.factories import TripFactory, UserFactory

pytestmark = pytest.mark.anyio

URL = '/inteligencia/passaportes/'
ORFAOS_URL = f'{URL}orfaos'
RESOURCE = 'inteligencia.passaportes'


@pytest.fixture(autouse=True)
def storage(monkeypatch):
    """Storage fake: sem rede, e o que a rota pediu fica visível."""
    fake = FakeStorage()
    monkeypatch.setattr(router_mod, 'upload_file', fake.upload)
    monkeypatch.setattr(router_mod, 'delete_file', fake.delete)
    monkeypatch.setattr(router_mod, 'get_signed_url', fake.url)
    return fake


async def _mk_trip_com(session, *, p_g, func, uae='11gt'):
    """Tripulante ativo de posto e função explícitos (p/ os filtros)."""
    user = UserFactory(unidade=uae, p_g=p_g)
    session.add(user)
    await session.flush()
    trip = TripFactory(user_id=user.id, uae=uae, func=func)
    session.add(trip)
    await session.commit()
    return user, trip


async def _mk_trip_de(session, user, *, passaporte_key=None, visa_key=None):
    """Tripulante da 11gt para um usuário já existente (ex.: o ator)."""
    trip = TripFactory(user_id=user.id, uae='11gt')
    session.add(trip)
    session.add(
        Passaporte(
            user_id=user.id,
            passaporte='AB123456',
            data_expedicao_passaporte=None,
            validade_passaporte=None,
            visa=None,
            data_expedicao_visa=None,
            validade_visa=None,
            passaporte_file_path=passaporte_key,
            visa_file_path=visa_key,
        )
    )
    await session.commit()
    return trip


async def _mk_orfao(session, *, passaporte_key=None, visa_key=None, **user):
    """Militar inativo da 11gt com registro de passaporte."""
    militar = UserFactory(unidade='11gt', **user)
    militar.active = False
    session.add(militar)
    await session.flush()
    session.add(
        Passaporte(
            user_id=militar.id,
            passaporte='ZZ111111',
            data_expedicao_passaporte=None,
            validade_passaporte=None,
            visa=None,
            data_expedicao_visa=None,
            validade_visa=None,
            passaporte_file_path=passaporte_key,
            visa_file_path=visa_key,
        )
    )
    await session.commit()
    return militar


def _ids(resp):
    return {row['user_id'] for row in resp.json()['data']}


# ── GET / — filtros da listagem ────────────────────────────────────


async def test_lista_filtra_por_posto_grad(client, session, token):
    a, _ = await _mk_trip_com(session, p_g='2s', func='pil')
    b, _ = await _mk_trip_com(session, p_g='3s', func='pil')
    c, _ = await _mk_trip_com(session, p_g='cb', func='pil')

    # Espaços e vírgula sobrando na query não viram filtro vazio.
    resp = await client.get(
        URL, params={'p_g': ' 2s , cb ,'}, headers=_auth(token)
    )

    assert resp.status_code == HTTPStatus.OK
    assert {a.id, c.id} <= _ids(resp)
    assert b.id not in _ids(resp)
    assert {row['p_g'] for row in resp.json()['data']} == {'2s', 'cb'}


async def test_lista_filtra_por_funcao(client, session, token):
    a, _ = await _mk_trip_com(session, p_g='2s', func='pil')
    b, _ = await _mk_trip_com(session, p_g='2s', func='oe')
    c, _ = await _mk_trip_com(session, p_g='2s', func='mc')

    resp = await client.get(
        URL, params={'funcao': 'oe, mc'}, headers=_auth(token)
    )

    assert resp.status_code == HTTPStatus.OK
    assert {b.id, c.id} <= _ids(resp)
    assert a.id not in _ids(resp)


async def test_lista_combina_filtros_de_posto_e_funcao(client, session, token):
    alvo, _ = await _mk_trip_com(session, p_g='2s', func='pil')
    outro_posto, _ = await _mk_trip_com(session, p_g='3s', func='pil')
    outra_func, _ = await _mk_trip_com(session, p_g='2s', func='oe')

    resp = await client.get(
        URL, params={'p_g': '2s', 'funcao': 'pil'}, headers=_auth(token)
    )

    assert resp.status_code == HTTPStatus.OK
    assert alvo.id in _ids(resp)
    assert outro_posto.id not in _ids(resp)
    assert outra_func.id not in _ids(resp)


async def test_lista_filtro_sem_correspondencia_devolve_vazio(
    client, session, token
):
    await _mk_trip_com(session, p_g='2s', func='pil')

    resp = await client.get(
        URL, params={'funcao': 'inexistente'}, headers=_auth(token)
    )

    assert resp.status_code == HTTPStatus.OK
    assert resp.json()['data'] == []


async def test_lista_sem_passaporte_traz_o_tripulante_com_null(
    client, session, token
):
    user, _ = await _mk_trip_com(session, p_g='2s', func='pil')

    resp = await client.get(URL, headers=_auth(token))

    (linha,) = [r for r in resp.json()['data'] if r['user_id'] == user.id]
    assert linha['passaporte'] is None


async def test_lista_so_expoe_urls_com_imagem_view(
    client, session, ator, conceder, token_ator
):
    """`passaportes.view` lista os dados; as URLs exigem `imagem.view`."""
    chave = 'passaporte/1/atual.jpg'
    user, _ = await _mk_trip(session, passaporte_key=chave)
    await conceder(ator, RESOURCE, 'view')

    sem = await client.get(URL, headers=_auth(await token_ator()))
    await conceder(ator, IMG_RESOURCE, 'view')
    com = await client.get(URL, headers=_auth(await token_ator()))

    assert sem.status_code == com.status_code == HTTPStatus.OK
    (linha_sem,) = [r for r in sem.json()['data'] if r['user_id'] == user.id]
    (linha_com,) = [r for r in com.json()['data'] if r['user_id'] == user.id]
    assert linha_sem['passaporte']['passaporte'] == 'AB123456'
    assert linha_sem['passaporte']['passaporte_url'] is None
    assert linha_com['passaporte']['passaporte_url'] == (
        f'https://storage.test/{BUCKET}/{chave}'
    )


# ── GET /user/{user_id} — dono × terceiro ──────────────────────────


async def test_by_user_dono_ve_o_proprio_passaporte_com_url_sem_permissao(
    client, session, ator, vincular_sem_permissao, token_ator
):
    chave = 'passaporte/1/atual.jpg'
    await _mk_trip_de(session, ator, passaporte_key=chave)
    await vincular_sem_permissao(ator, '11gt')

    resp = await client.get(
        f'{URL}user/{ator.id}', headers=_auth(await token_ator())
    )

    assert resp.status_code == HTTPStatus.OK
    data = resp.json()['data']
    assert data['passaporte'] == 'AB123456'
    assert data['passaporte_url'] == f'https://storage.test/{BUCKET}/{chave}'
    assert data['visa_url'] is None


async def test_by_user_terceiro_com_view_ve_dados_mas_nao_a_url(
    client, session, ator, conceder, token_ator
):
    user, _ = await _mk_trip(
        session, passaporte_key='passaporte/1/atual.jpg', visa_key='visa/1/v'
    )
    await conceder(ator, RESOURCE, 'view')

    resp = await client.get(
        f'{URL}user/{user.id}', headers=_auth(await token_ator())
    )

    assert resp.status_code == HTTPStatus.OK
    data = resp.json()['data']
    assert data['passaporte'] == 'AB123456'
    assert data['passaporte_url'] is None
    assert data['visa_url'] is None


async def test_by_user_terceiro_com_imagem_view_ve_as_urls(
    client, session, ator, conceder, token_ator
):
    pp, vv = 'passaporte/1/p.jpg', 'visa/1/v.jpg'
    user, _ = await _mk_trip(session, passaporte_key=pp, visa_key=vv)
    await conceder(ator, RESOURCE, 'view')
    await conceder(ator, IMG_RESOURCE, 'view')

    resp = await client.get(
        f'{URL}user/{user.id}', headers=_auth(await token_ator())
    )

    assert resp.status_code == HTTPStatus.OK
    data = resp.json()['data']
    assert data['passaporte_url'] == f'https://storage.test/{BUCKET}/{pp}'
    assert data['visa_url'] == f'https://storage.test/{BUCKET}/{vv}'


async def test_by_user_terceiro_sem_view_403(client, session, token_sem_perm):
    user, _ = await _mk_trip(session, passaporte=True)

    resp = await client.get(
        f'{URL}user/{user.id}', headers=_auth(token_sem_perm)
    )

    assert resp.status_code == HTTPStatus.FORBIDDEN


# ── PUT /{trip_id} — upsert ────────────────────────────────────────


async def _put(client, token, trip_id, **corpo):
    return await client.put(
        f'{URL}{trip_id}', json=corpo, headers=_auth(token)
    )


async def test_upsert_cria_o_passaporte_normalizando_o_numero(
    client, session, token
):
    user, trip = await _mk_trip(session)
    assert await _registro(session, user.id) is None

    resp = await _put(
        client,
        token,
        trip.id,
        passaporte='  ab123456 ',
        validade_passaporte='2030-05-01',
        data_expedicao_passaporte='2020-05-01',
    )

    assert resp.status_code == HTTPStatus.OK
    assert resp.json()['message'] == 'Passaporte cadastrado com sucesso'
    reg = await _registro(session, user.id)
    assert reg.passaporte == 'AB123456'  # strip + upper
    assert str(reg.validade_passaporte) == '2030-05-01'
    assert reg.visa is None
    assert reg.status_passaporte == 'disponivel'  # default do schema
    assert reg.passaporte_file_path is None


async def test_upsert_atualizacao_parcial_so_toca_o_que_veio(
    client, session, token
):
    user, trip = await _mk_trip(session, passaporte=True)

    resp = await _put(client, token, trip.id, validade_passaporte='2031-01-02')

    assert resp.status_code == HTTPStatus.OK
    assert resp.json()['message'] == 'Passaporte atualizado com sucesso'
    reg = await _registro(session, user.id)
    assert str(reg.validade_passaporte) == '2031-01-02'
    assert reg.passaporte == 'AB123456'  # não veio no corpo: preservado
    assert reg.visa == 'VV998877'
    assert reg.status_passaporte == 'disponivel'


async def test_upsert_status_enviado_e_gravado_sem_apagar_o_resto(
    client, session, token
):
    user, trip = await _mk_trip(session, passaporte=True)

    resp = await _put(client, token, trip.id, status_passaporte='missao')

    assert resp.status_code == HTTPStatus.OK
    reg = await _registro(session, user.id)
    assert reg.status_passaporte == 'missao'
    assert reg.passaporte == 'AB123456'
    assert reg.visa == 'VV998877'


async def test_upsert_null_explicito_limpa_o_campo(client, session, token):
    user, trip = await _mk_trip(session, passaporte=True)

    resp = await _put(client, token, trip.id, visa=None)

    assert resp.status_code == HTTPStatus.OK
    reg = await _registro(session, user.id)
    assert reg.visa is None
    assert reg.passaporte == 'AB123456'


async def test_upsert_nao_mexe_nas_imagens(client, session, token, storage):
    pp, vv = 'passaporte/1/p.jpg', 'visa/1/v.jpg'
    user, trip = await _mk_trip(session, passaporte_key=pp, visa_key=vv)
    storage.objetos.update({pp: b'p', vv: b'v'})

    resp = await _put(client, token, trip.id, passaporte='CD000111')

    assert resp.status_code == HTTPStatus.OK
    reg = await _registro(session, user.id)
    assert reg.passaporte == 'CD000111'
    assert (reg.passaporte_file_path, reg.visa_file_path) == (pp, vv)
    assert storage.deletes == []
    assert storage.objetos == {pp: b'p', vv: b'v'}


async def test_upsert_so_com_update_nao_cadastra_403(
    client, session, ator, conceder, token_ator
):
    """Cadastrar novo exige 'create'; 'update' não basta."""
    await conceder(ator, RESOURCE, 'update')
    user, trip = await _mk_trip(session)

    resp = await _put(
        client, await token_ator(), trip.id, passaporte='AB123456'
    )

    assert resp.status_code == HTTPStatus.FORBIDDEN
    assert resp.json()['message'] == 'Permissão negada: passaportes.create'
    assert await _registro(session, user.id) is None


async def test_upsert_so_com_create_nao_atualiza_403(
    client, session, ator, conceder, token_ator
):
    """Editar exige 'update'; 'create' não basta."""
    await conceder(ator, RESOURCE, 'create')
    user, trip = await _mk_trip(session, passaporte=True)

    resp = await _put(client, await token_ator(), trip.id, passaporte='XX1')

    assert resp.status_code == HTTPStatus.FORBIDDEN
    assert resp.json()['message'] == 'Permissão negada: passaportes.update'
    assert (await _registro(session, user.id)).passaporte == 'AB123456'


async def test_upsert_com_create_cadastra(
    client, session, ator, conceder, token_ator
):
    await conceder(ator, RESOURCE, 'create')
    user, trip = await _mk_trip(session)

    resp = await _put(
        client, await token_ator(), trip.id, passaporte='AB123456'
    )

    assert resp.status_code == HTTPStatus.OK
    assert (await _registro(session, user.id)).passaporte == 'AB123456'


async def test_upsert_com_update_atualiza(
    client, session, ator, conceder, token_ator
):
    await conceder(ator, RESOURCE, 'update')
    user, trip = await _mk_trip(session, passaporte=True)

    resp = await _put(
        client, await token_ator(), trip.id, passaporte='NOVO0001'
    )

    assert resp.status_code == HTTPStatus.OK
    assert (await _registro(session, user.id)).passaporte == 'NOVO0001'


async def test_upsert_sem_permissao_403(client, session, token_sem_perm):
    user, trip = await _mk_trip(session)

    resp = await _put(client, token_sem_perm, trip.id, passaporte='AB1')

    assert resp.status_code == HTTPStatus.FORBIDDEN
    assert await _registro(session, user.id) is None


async def test_upsert_tripulante_inexistente_404(client, token):
    resp = await _put(client, token, 999999, passaporte='AB123456')

    assert resp.status_code == HTTPStatus.NOT_FOUND
    assert resp.json()['message'] == 'Tripulante não encontrado'


async def test_upsert_tripulante_inativo_404_e_nao_cria(
    client, session, token
):
    user, trip = await _mk_trip(session, trip_ativo=False)

    resp = await _put(client, token, trip.id, passaporte='AB123456')

    assert resp.status_code == HTTPStatus.NOT_FOUND
    assert await _registro(session, user.id) is None


async def test_upsert_data_de_expedicao_apos_validade_422(
    client, session, token
):
    user, trip = await _mk_trip(session, passaporte=True)

    resp = await _put(
        client,
        token,
        trip.id,
        data_expedicao_passaporte='2030-01-01',
        validade_passaporte='2020-01-01',
    )

    assert resp.status_code == HTTPStatus.UNPROCESSABLE_ENTITY
    assert (await _registro(session, user.id)).validade_passaporte is None


# ── DELETE /{trip_id} ──────────────────────────────────────────────


async def test_delete_passaporte_remove_registro_e_as_duas_imagens(
    client, session, token, storage
):
    pp, vv = 'passaporte/1/p.jpg', 'visa/1/v.jpg'
    user, trip = await _mk_trip(session, passaporte_key=pp, visa_key=vv)
    storage.objetos.update({pp: b'p', vv: b'v'})

    resp = await client.delete(f'{URL}{trip.id}', headers=_auth(token))

    assert resp.status_code == HTTPStatus.OK
    assert resp.json()['message'] == 'Passaporte removido com sucesso'
    assert await _registro(session, user.id) is None
    assert sorted(storage.deletes) == sorted([(BUCKET, pp), (BUCKET, vv)])
    assert storage.objetos == {}


async def test_delete_passaporte_sem_imagens_nao_chama_o_bucket(
    client, session, token, storage
):
    user, trip = await _mk_trip(session, passaporte=True)

    resp = await client.delete(f'{URL}{trip.id}', headers=_auth(token))

    assert resp.status_code == HTTPStatus.OK
    assert await _registro(session, user.id) is None
    assert storage.deletes == []


async def test_delete_passaporte_so_remove_o_do_tripulante_alvo(
    client, session, token, storage
):
    pp, outro = 'passaporte/1/p.jpg', 'passaporte/2/outro.jpg'
    alvo, trip = await _mk_trip(session, passaporte_key=pp)
    vizinho, _ = await _mk_trip(session, passaporte_key=outro)
    storage.objetos.update({pp: b'p', outro: b'o'})

    resp = await client.delete(f'{URL}{trip.id}', headers=_auth(token))

    assert resp.status_code == HTTPStatus.OK
    assert await _registro(session, alvo.id) is None
    assert (await _registro(session, vizinho.id)).passaporte_file_path == outro
    assert storage.objetos == {outro: b'o'}


async def test_delete_passaporte_tolera_falha_ao_limpar_o_bucket(
    client, session, token, storage
):
    """Registro já saiu do banco: falha no bucket vira só log e as demais
    imagens ainda são tentadas."""
    pp, vv = 'passaporte/1/p.jpg', 'visa/1/v.jpg'
    user, trip = await _mk_trip(session, passaporte_key=pp, visa_key=vv)
    storage.falha_no_delete = True

    resp = await client.delete(f'{URL}{trip.id}', headers=_auth(token))

    assert resp.status_code == HTTPStatus.OK
    assert resp.json()['message'] == 'Passaporte removido com sucesso'
    assert await _registro(session, user.id) is None
    assert sorted(storage.deletes) == sorted([(BUCKET, pp), (BUCKET, vv)])


async def test_delete_passaporte_sem_registro_404(
    client, session, token, storage
):
    _, trip = await _mk_trip(session)

    resp = await client.delete(f'{URL}{trip.id}', headers=_auth(token))

    assert resp.status_code == HTTPStatus.NOT_FOUND
    assert resp.json()['message'] == 'Passaporte não encontrado'
    assert storage.deletes == []


async def test_delete_passaporte_tripulante_inexistente_404(client, token):
    resp = await client.delete(f'{URL}999999', headers=_auth(token))

    assert resp.status_code == HTTPStatus.NOT_FOUND
    assert resp.json()['message'] == 'Tripulante não encontrado'


async def test_delete_passaporte_sem_permissao_403_e_preserva(
    client, session, token_sem_perm, storage
):
    chave = 'passaporte/1/atual.jpg'
    user, trip = await _mk_trip(session, passaporte_key=chave)
    storage.objetos[chave] = b'atual'

    resp = await client.delete(
        f'{URL}{trip.id}', headers=_auth(token_sem_perm)
    )

    assert resp.status_code == HTTPStatus.FORBIDDEN
    assert (await _registro(session, user.id)).passaporte_file_path == chave
    assert storage.objetos == {chave: b'atual'}
    assert storage.deletes == []


async def test_delete_passaporte_so_com_update_403(
    client, session, ator, conceder, token_ator
):
    """Remover o registro exige 'delete'; 'update' não basta."""
    await conceder(ator, RESOURCE, 'update')
    user, trip = await _mk_trip(session, passaporte=True)

    resp = await client.delete(
        f'{URL}{trip.id}', headers=_auth(await token_ator())
    )

    assert resp.status_code == HTTPStatus.FORBIDDEN
    assert await _registro(session, user.id) is not None


async def test_delete_passaporte_com_permissao_delete(
    client, session, ator, conceder, token_ator
):
    await conceder(ator, RESOURCE, 'delete')
    user, trip = await _mk_trip(session, passaporte=True)

    resp = await client.delete(
        f'{URL}{trip.id}', headers=_auth(await token_ator())
    )

    assert resp.status_code == HTTPStatus.OK
    assert await _registro(session, user.id) is None


# ── DELETE /orfaos — bucket ────────────────────────────────────────


async def _orfaos(client, token, *user_ids):
    return await client.request(
        'DELETE',
        ORFAOS_URL,
        json={'user_ids': list(user_ids)},
        headers=_auth(token),
    )


async def test_orfaos_delete_limpa_as_imagens_do_bucket(
    client, session, token, storage
):
    p1, v1 = 'passaporte/1/p.jpg', 'visa/1/v.jpg'
    p2 = 'passaporte/2/p.jpg'
    a = await _mk_orfao(session, passaporte_key=p1, visa_key=v1)
    b = await _mk_orfao(session, passaporte_key=p2)
    sem_imagem = await _mk_orfao(session)
    storage.objetos.update({p1: b'1', v1: b'v', p2: b'2'})

    resp = await _orfaos(client, token, a.id, b.id, sem_imagem.id)

    assert resp.status_code == HTTPStatus.OK
    assert resp.json()['data'] == {'registros': 3, 'imagens': 3}
    assert resp.json()['message'] == '3 registro(s) de passaporte removido(s)'
    assert sorted(storage.deletes) == sorted([
        (BUCKET, p1),
        (BUCKET, v1),
        (BUCKET, p2),
    ])
    assert storage.objetos == {}
    for militar in (a, b, sem_imagem):
        assert await _registro(session, militar.id) is None


async def test_orfaos_delete_tolera_falha_no_bucket(
    client, session, token, storage
):
    """Registro sai do banco mesmo se o bucket falhar; `imagens` só conta
    o que de fato foi removido."""
    pp, vv = 'passaporte/1/p.jpg', 'visa/1/v.jpg'
    militar = await _mk_orfao(session, passaporte_key=pp, visa_key=vv)
    storage.falha_no_delete = True

    resp = await _orfaos(client, token, militar.id)

    assert resp.status_code == HTTPStatus.OK
    assert resp.json()['data'] == {'registros': 1, 'imagens': 0}
    assert await _registro(session, militar.id) is None
    assert sorted(storage.deletes) == sorted([(BUCKET, pp), (BUCKET, vv)])


async def test_orfaos_delete_nao_toca_militar_ativo(
    client, session, token, storage
):
    """Só inativos são órfãos: um id de militar ativo é ignorado."""
    chave = 'passaporte/1/p.jpg'
    ativo, _ = await _mk_trip(session, passaporte_key=chave)
    storage.objetos[chave] = b'p'

    resp = await _orfaos(client, token, ativo.id)

    assert resp.status_code == HTTPStatus.OK
    assert resp.json()['data'] == {'registros': 0, 'imagens': 0}
    assert (await _registro(session, ativo.id)).passaporte_file_path == chave
    assert storage.objetos == {chave: b'p'}
    assert storage.deletes == []


async def test_orfaos_delete_sem_permissao_403_e_preserva(
    client, session, token_sem_perm, storage
):
    chave = 'passaporte/1/p.jpg'
    militar = await _mk_orfao(session, passaporte_key=chave)
    storage.objetos[chave] = b'p'

    resp = await _orfaos(client, token_sem_perm, militar.id)

    assert resp.status_code == HTTPStatus.FORBIDDEN
    assert await _registro(session, militar.id) is not None
    assert storage.deletes == []


async def test_orfaos_lista_conta_as_imagens(client, session, token):
    await _mk_orfao(session, passaporte_key='passaporte/1/p.jpg')
    await _mk_orfao(
        session, passaporte_key='passaporte/2/p.jpg', visa_key='visa/2/v.jpg'
    )

    resp = await client.get(ORFAOS_URL, headers=_auth(token))

    assert resp.status_code == HTTPStatus.OK
    data = resp.json()['data']
    assert data['total_registros'] == 2
    assert data['total_imagens'] == 3
    assert sorted(
        (i['tem_passaporte'], i['tem_visa']) for i in data['itens']
    ) == [
        (True, False),
        (True, True),
    ]
