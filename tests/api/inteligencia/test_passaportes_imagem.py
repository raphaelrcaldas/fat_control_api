"""Imagens de passaporte/visto (`/inteligencia/passaportes/{trip_id}/imagem`).

Upload (`POST`) e exclusão (`DELETE`). O storage é simulado em memória: a
rota importa `upload_file`/`delete_file`/`get_signed_url` por nome, então a
fixture `storage` (autouse) troca esses três no módulo do router e nenhuma
chamada de rede acontece. O gate do upload resolve `create` (primeira
imagem do tipo) ou `update` (substituição) no handler; o do delete é
`delete` direto na rota. Os demais caminhos do módulo estão em
`test_passaportes_scope.py` e `test_passaportes_escrita.py` (listagem,
upsert, delete e órfãos).
"""

import re
from http import HTTPStatus
from io import BytesIO

import pytest
from botocore.exceptions import ClientError, EndpointConnectionError
from PIL import Image
from sqlalchemy import select

from fcontrol_api.models.inteligencia.passaportes import Passaporte
from fcontrol_api.routers.inteligencia import passaportes as router_mod
from tests.factories import TripFactory, UserFactory

pytestmark = pytest.mark.anyio

URL = '/inteligencia/passaportes/'
IMG_RESOURCE = 'inteligencia.passaportes.imagem'
BUCKET = 'inteligencia'
STORAGE_INDISPONIVEL = (
    'Armazenamento indisponível; nada foi alterado. Tente novamente.'
)
JPEG_MAGIC = b'\xff\xd8\xff'


def _auth(token):
    return {'Authorization': f'Bearer {token}'}


def _img(fmt='JPEG', size=(40, 30), mode='RGB'):
    buf = BytesIO()
    Image.new(mode, size, 'red').save(buf, format=fmt)
    return buf.getvalue()


def _arquivo(conteudo, nome='doc.jpg', mime='image/jpeg'):
    return {'file': (nome, conteudo, mime)}


# ── Fixtures ──────────────────────────────────────────────────────


class FakeStorage:
    """Bucket em memória que registra o que o router pediu."""

    def __init__(self):
        self.objetos: dict[str, bytes] = {}
        self.uploads: list[dict] = []
        self.deletes: list[tuple[str, str]] = []
        self.falha_no_delete = False
        # Exceção a levantar no upload (None = sem falha).
        self.erro_no_upload: Exception | None = None

    def upload(self, bucket, path, data, content_type, size):
        if self.erro_no_upload is not None:
            raise self.erro_no_upload
        self.uploads.append({
            'bucket': bucket,
            'path': path,
            'content_type': content_type,
            'size': size,
        })
        self.objetos[path] = data

    def delete(self, bucket, path):
        self.deletes.append((bucket, path))
        if self.falha_no_delete:
            raise EndpointConnectionError(endpoint_url='https://storage.test')
        self.objetos.pop(path, None)

    @staticmethod
    def url(bucket, path, expires=900, content_disposition=None):
        return f'https://storage.test/{bucket}/{path}'


@pytest.fixture(autouse=True)
def storage(monkeypatch):
    """Storage fake para todo teste do arquivo (barra rede real)."""
    fake = FakeStorage()
    monkeypatch.setattr(router_mod, 'upload_file', fake.upload)
    monkeypatch.setattr(router_mod, 'delete_file', fake.delete)
    monkeypatch.setattr(router_mod, 'get_signed_url', fake.url)
    return fake


async def _mk_trip(
    session,
    *,
    uae='11gt',
    trip_ativo=True,
    nome_guerra=None,
    passaporte=False,
    passaporte_key=None,
    visa_key=None,
):
    extra = {'nome_guerra': nome_guerra} if nome_guerra else {}
    user = UserFactory(unidade=uae, **extra)
    session.add(user)
    await session.flush()
    trip = TripFactory(
        user_id=user.id,
        uae=uae,
        active=trip_ativo,
        proj='kc-390' if uae == '11gt' else 'c-130',
    )
    session.add(trip)
    if passaporte or passaporte_key or visa_key:
        session.add(
            Passaporte(
                user_id=user.id,
                passaporte='AB123456',
                data_expedicao_passaporte=None,
                validade_passaporte=None,
                visa='VV998877',
                data_expedicao_visa=None,
                validade_visa=None,
                passaporte_file_path=passaporte_key,
                visa_file_path=visa_key,
            )
        )
    await session.commit()
    return user, trip


async def _registro(session, user_id):
    """Relê o passaporte do banco (`populate_existing` ignora o cache)."""
    return await session.scalar(
        select(Passaporte)
        .where(Passaporte.user_id == user_id)
        .execution_options(populate_existing=True)
    )


async def _upload(client, token, trip_id, tipo='passaporte', **arquivo):
    kwargs = arquivo or {'files': _arquivo(_img())}
    return await client.post(
        f'{URL}{trip_id}/imagem/{tipo}', headers=_auth(token), **kwargs
    )


# ── POST /{trip_id}/imagem/{tipo} ──────────────────────────────────


async def test_upload_passaporte_cria_registro_e_grava_no_bucket(
    client, session, token, storage
):
    user, trip = await _mk_trip(session)
    assert await _registro(session, user.id) is None

    resp = await _upload(client, token, trip.id)

    assert resp.status_code == HTTPStatus.OK
    assert resp.json()['message'] == 'Imagem enviada com sucesso'
    reg = await _registro(session, user.id)
    assert reg is not None
    assert reg.passaporte is None  # registro nasce vazio, só com a imagem
    assert reg.visa_file_path is None
    assert re.fullmatch(
        rf'passaporte/{user.id}/\d{{8}}_\d{{6}}_{user.nome_guerra}\.jpg',
        reg.passaporte_file_path,
    )
    (up,) = storage.uploads
    assert up['bucket'] == BUCKET
    assert up['path'] == reg.passaporte_file_path
    assert up['content_type'] == 'image/jpeg'
    assert up['size'] == len(storage.objetos[up['path']])
    assert storage.objetos[up['path']].startswith(JPEG_MAGIC)
    data = resp.json()['data']
    assert data['passaporte_url'] == (
        f'https://storage.test/{BUCKET}/{reg.passaporte_file_path}'
    )
    assert data['visa_url'] is None


async def test_upload_visa_usa_prefixo_e_coluna_proprios(
    client, session, token, storage
):
    user, trip = await _mk_trip(session)

    resp = await _upload(client, token, trip.id, 'visa')

    assert resp.status_code == HTTPStatus.OK
    reg = await _registro(session, user.id)
    assert reg.passaporte_file_path is None
    assert reg.visa_file_path.startswith(f'visa/{user.id}/')
    assert resp.json()['data']['visa_url'].endswith(reg.visa_file_path)
    assert resp.json()['data']['passaporte_url'] is None


async def test_upload_png_e_normalizado_para_jpeg(
    client, session, token, storage
):
    user, trip = await _mk_trip(session)

    resp = await _upload(
        client,
        token,
        trip.id,
        files=_arquivo(_img('PNG', mode='RGBA'), 'doc.png', 'image/png'),
    )

    assert resp.status_code == HTTPStatus.OK
    (up,) = storage.uploads
    assert up['path'].endswith('.jpg')
    assert storage.objetos[up['path']].startswith(JPEG_MAGIC)


async def test_upload_nome_de_guerra_vira_slug_ascii(
    client, session, token, storage
):
    _, trip = await _mk_trip(session, nome_guerra='Zé Ação')

    resp = await _upload(client, token, trip.id)

    assert resp.status_code == HTTPStatus.OK
    (up,) = storage.uploads
    assert up['path'].endswith('_ze_acao.jpg')


async def test_upload_preserva_dados_textuais_do_registro(
    client, session, token
):
    user, trip = await _mk_trip(session, passaporte=True)

    resp = await _upload(client, token, trip.id)

    assert resp.status_code == HTTPStatus.OK
    reg = await _registro(session, user.id)
    assert reg.passaporte == 'AB123456'
    assert reg.visa == 'VV998877'
    assert reg.passaporte_file_path is not None


async def test_upload_substitui_imagem_e_remove_a_antiga(
    client, session, token, storage
):
    antiga = 'passaporte/1/antiga.jpg'
    user, trip = await _mk_trip(session, passaporte_key=antiga)
    storage.objetos[antiga] = b'velho'

    resp = await _upload(client, token, trip.id)

    assert resp.status_code == HTTPStatus.OK
    reg = await _registro(session, user.id)
    assert reg.passaporte_file_path != antiga
    assert antiga not in storage.objetos
    assert storage.deletes == [(BUCKET, antiga)]
    assert reg.passaporte_file_path in storage.objetos


async def test_upload_nao_mexe_na_imagem_do_outro_tipo(
    client, session, token, storage
):
    outra = 'visa/1/visto.jpg'
    user, trip = await _mk_trip(session, visa_key=outra)
    storage.objetos[outra] = b'visto'

    resp = await _upload(client, token, trip.id, 'passaporte')

    assert resp.status_code == HTTPStatus.OK
    reg = await _registro(session, user.id)
    assert reg.visa_file_path == outra
    assert storage.objetos[outra] == b'visto'
    assert storage.deletes == []


async def test_upload_tolera_falha_ao_remover_a_antiga(
    client, session, token, storage
):
    antiga = 'passaporte/1/antiga.jpg'
    user, trip = await _mk_trip(session, passaporte_key=antiga)
    storage.falha_no_delete = True

    resp = await _upload(client, token, trip.id)

    assert resp.status_code == HTTPStatus.OK
    assert storage.deletes == [(BUCKET, antiga)]  # a rota tentou remover
    reg = await _registro(session, user.id)
    assert reg.passaporte_file_path != antiga
    assert reg.passaporte_file_path in storage.objetos


@pytest.fixture
def transacao(session, monkeypatch):
    """Registra commit/rollback da sessão compartilhada com a rota.

    O rollback do handler desfaz a transação inteira do teste (o client
    compartilha a sessão da fixture), então reler o banco depois dele não
    distingue "nada gravado" de "setup desfeito". O que se afirma é o
    contrato: a rota reverte e nunca confirma. Em produção cada requisição
    tem a sua sessão.
    """
    chamadas = {'commit': 0, 'rollback': 0}
    commit, rollback = session.commit, session.rollback

    async def commit_espiao():
        chamadas['commit'] += 1
        await commit()

    async def rollback_espiao():
        chamadas['rollback'] += 1
        await rollback()

    monkeypatch.setattr(session, 'commit', commit_espiao)
    monkeypatch.setattr(session, 'rollback', rollback_espiao)
    return chamadas


@pytest.mark.parametrize(
    'erro',
    [
        EndpointConnectionError(endpoint_url='https://storage.test'),
        ClientError(
            {'Error': {'Code': 'SlowDown', 'Message': 'x'}}, 'PutObject'
        ),
    ],
    ids=['botocore-endpoint', 'client-error'],
)
async def test_upload_com_storage_fora_do_ar_503_e_nao_toca_no_bucket(
    client, session, token, storage, transacao, erro
):
    """Storage fora: 503 no envelope, sem commit e sem mexer no bucket."""
    antiga = 'passaporte/1/antiga.jpg'
    _, trip = await _mk_trip(session, passaporte_key=antiga)
    storage.objetos[antiga] = b'velho'
    storage.erro_no_upload = erro
    transacao.update(commit=0, rollback=0)  # zera o que o setup contou

    resp = await _upload(client, token, trip.id)

    assert resp.status_code == HTTPStatus.SERVICE_UNAVAILABLE
    assert resp.json()['status'] == 'error'
    assert resp.json()['message'] == STORAGE_INDISPONIVEL
    assert transacao == {'commit': 0, 'rollback': 1}
    assert storage.uploads == []
    assert storage.deletes == []  # a imagem antiga segue no bucket
    assert storage.objetos == {antiga: b'velho'}


@pytest.mark.parametrize(
    'erro',
    [
        EndpointConnectionError(endpoint_url='https://storage.test'),
        ClientError(
            {'Error': {'Code': 'SlowDown', 'Message': 'x'}}, 'PutObject'
        ),
    ],
    ids=['botocore-endpoint', 'client-error'],
)
async def test_upload_com_storage_fora_do_ar_nao_cria_registro(
    client, session, token, storage, transacao, erro
):
    """Primeiro envio sem storage: o `Passaporte` pendente é descartado."""
    _, trip = await _mk_trip(session)
    storage.erro_no_upload = erro
    transacao.update(commit=0, rollback=0)

    resp = await _upload(client, token, trip.id)

    assert resp.status_code == HTTPStatus.SERVICE_UNAVAILABLE
    assert resp.json()['status'] == 'error'
    assert resp.json()['message'] == STORAGE_INDISPONIVEL
    assert transacao == {'commit': 0, 'rollback': 1}
    assert not [o for o in session.new if isinstance(o, Passaporte)]
    assert storage.objetos == {}


async def test_upload_falha_no_commit_remove_o_objeto_enviado(
    client, session, token, storage, monkeypatch
):
    """Rollback storage↔banco: sem commit, o objeto novo não fica órfão."""
    _, trip = await _mk_trip(session)

    async def commit_quebrado():
        raise RuntimeError('banco fora do ar')

    monkeypatch.setattr(session, 'commit', commit_quebrado)

    # Sem handler genérico, a exceção propaga até o cliente de teste.
    with pytest.raises(RuntimeError, match='banco fora do ar'):
        await _upload(client, token, trip.id)

    (up,) = storage.uploads
    assert storage.deletes == [(BUCKET, up['path'])]
    assert storage.objetos == {}


async def test_upload_falha_no_commit_e_na_compensacao_propaga_a_do_commit(
    client, session, token, storage, monkeypatch
):
    """Se remover o objeto também falha, sobe o erro do commit."""
    _, trip = await _mk_trip(session)
    storage.falha_no_delete = True

    async def commit_quebrado():
        raise RuntimeError('banco fora do ar')

    monkeypatch.setattr(session, 'commit', commit_quebrado)

    # A exceção do storage (EndpointConnectionError) não pode mascarar a
    # do commit.
    with pytest.raises(RuntimeError, match='banco fora do ar'):
        await _upload(client, token, trip.id)

    (up,) = storage.uploads
    assert storage.deletes == [(BUCKET, up['path'])]  # a remoção foi tentada


async def test_upload_tipo_invalido_422(client, session, token, storage):
    _, trip = await _mk_trip(session)

    resp = await _upload(client, token, trip.id, 'cnh')

    assert resp.status_code == HTTPStatus.UNPROCESSABLE_ENTITY
    assert storage.uploads == []


async def test_upload_sem_arquivo_422(client, session, token, storage):
    _, trip = await _mk_trip(session)

    resp = await client.post(
        f'{URL}{trip.id}/imagem/passaporte', headers=_auth(token)
    )

    assert resp.status_code == HTTPStatus.UNPROCESSABLE_ENTITY
    assert storage.uploads == []


async def test_upload_trip_id_nao_numerico_422(client, token):
    resp = await _upload(client, token, 'abc')

    assert resp.status_code == HTTPStatus.UNPROCESSABLE_ENTITY


async def _assert_recusado(session, storage, user, resp, mensagem):
    assert resp.status_code == HTTPStatus.BAD_REQUEST
    assert resp.json()['message'] == mensagem
    assert storage.uploads == []
    assert storage.objetos == {}
    assert await _registro(session, user.id) is None


async def test_upload_acima_de_10mb_400(client, session, token, storage):
    user, trip = await _mk_trip(session)
    grande = JPEG_MAGIC + b'\x00' * (router_mod.MAX_FILE_SIZE + 1)

    resp = await _upload(client, token, trip.id, files=_arquivo(grande))

    await _assert_recusado(
        session, storage, user, resp, 'Arquivo excede o limite de 10 MB'
    )


async def test_upload_no_limite_de_10mb_passa_do_teto(
    client, session, token, storage
):
    """Exatamente 10 MB não cai no teto de tamanho (cai na decodificação)."""
    user, trip = await _mk_trip(session)
    no_limite = JPEG_MAGIC + b'\x00' * (router_mod.MAX_FILE_SIZE - 3)
    assert len(no_limite) == router_mod.MAX_FILE_SIZE

    resp = await _upload(client, token, trip.id, files=_arquivo(no_limite))

    await _assert_recusado(
        session, storage, user, resp, 'Imagem inválida ou corrompida'
    )


@pytest.mark.parametrize(
    ('conteudo', 'nome', 'mime'),
    [
        (b'%PDF-1.4\n%conteudo\n%%EOF\n', 'doc.pdf', 'application/pdf'),
        (b'texto qualquer', 'doc.txt', 'text/plain'),
        (b'GIF89a\x01\x00\x01\x00', 'doc.gif', 'image/gif'),
        (b'', 'vazio.jpg', 'image/jpeg'),
    ],
)
async def test_upload_arquivo_que_nao_e_jpg_png_400(
    client, session, token, storage, conteudo, nome, mime
):
    user, trip = await _mk_trip(session)

    resp = await _upload(
        client, token, trip.id, files=_arquivo(conteudo, nome, mime)
    )

    await _assert_recusado(
        session, storage, user, resp, 'Arquivo não é uma imagem JPG/PNG válida'
    )


async def test_upload_valida_pelo_conteudo_e_nao_pelo_mime(
    client, session, token, storage
):
    """Texto com nome/mime de imagem é recusado; imagem real com mime
    errado é aceita."""
    user, trip = await _mk_trip(session)

    falso = await _upload(
        client,
        token,
        trip.id,
        files=_arquivo(b'<html></html>', 'doc.jpg', 'image/jpeg'),
    )
    real = await _upload(
        client,
        token,
        trip.id,
        files=_arquivo(_img(), 'doc.bin', 'application/octet-stream'),
    )

    assert falso.status_code == HTTPStatus.BAD_REQUEST
    assert real.status_code == HTTPStatus.OK
    assert len(storage.uploads) == 1


async def test_upload_jpeg_corrompido_400(client, session, token, storage):
    user, trip = await _mk_trip(session)

    resp = await _upload(
        client,
        token,
        trip.id,
        files=_arquivo(JPEG_MAGIC + b'\x00' * 50),
    )

    await _assert_recusado(
        session, storage, user, resp, 'Imagem inválida ou corrompida'
    )


async def test_upload_imagem_com_pixels_demais_400(
    client, session, token, storage
):
    """Barra decompression bomb: poucos KB que decodificam para > 50 MP."""
    user, trip = await _mk_trip(session)
    bomba = _img('PNG', size=(8000, 7000), mode='L')
    assert len(bomba) < router_mod.MAX_FILE_SIZE

    resp = await _upload(
        client,
        token,
        trip.id,
        files=_arquivo(bomba, 'bomba.png', 'image/png'),
    )

    await _assert_recusado(
        session, storage, user, resp, 'Imagem excede o limite de dimensões'
    )


async def test_upload_recusado_nao_apaga_a_imagem_existente(
    client, session, token, storage
):
    existente = 'passaporte/1/atual.jpg'
    user, trip = await _mk_trip(session, passaporte_key=existente)
    storage.objetos[existente] = b'atual'

    resp = await _upload(
        client, token, trip.id, files=_arquivo(b'texto qualquer', 'a.txt')
    )

    assert resp.status_code == HTTPStatus.BAD_REQUEST
    reg = await _registro(session, user.id)
    assert reg.passaporte_file_path == existente
    assert storage.objetos == {existente: b'atual'}
    assert storage.deletes == []


async def test_upload_tripulante_inexistente_404(client, token, storage):
    resp = await _upload(client, token, 999999)

    assert resp.status_code == HTTPStatus.NOT_FOUND
    assert resp.json()['message'] == 'Tripulante não encontrado'
    assert storage.uploads == []


async def test_upload_tripulante_inativo_404(client, session, token, storage):
    user, trip = await _mk_trip(session, trip_ativo=False)

    resp = await _upload(client, token, trip.id)

    assert resp.status_code == HTTPStatus.NOT_FOUND
    assert resp.json()['message'] == 'Tripulante não encontrado'
    assert storage.uploads == []
    assert await _registro(session, user.id) is None


async def test_upload_cross_org_404_e_nao_grava(
    client, session, token, storage
):
    user, trip = await _mk_trip(session, uae='1gt')

    resp = await _upload(client, token, trip.id)

    assert resp.status_code == HTTPStatus.NOT_FOUND
    assert resp.json()['message'] == 'Tripulante não encontrado'
    assert storage.uploads == []
    assert await _registro(session, user.id) is None


async def test_upload_cross_org_nao_altera_imagem_existente(
    client, session, token, storage
):
    chave = 'passaporte/9/alheia.jpg'
    user, trip = await _mk_trip(session, uae='1gt', passaporte_key=chave)
    storage.objetos[chave] = b'alheia'

    resp = await _upload(client, token, trip.id)

    assert resp.status_code == HTTPStatus.NOT_FOUND
    reg = await _registro(session, user.id)
    assert reg.passaporte_file_path == chave
    assert storage.objetos == {chave: b'alheia'}
    assert storage.deletes == []


async def test_upload_sem_permissao_403_e_nao_grava(
    client, session, token_sem_perm, storage
):
    user, trip = await _mk_trip(session)

    resp = await _upload(client, token_sem_perm, trip.id)

    assert resp.status_code == HTTPStatus.FORBIDDEN
    assert storage.uploads == []
    assert await _registro(session, user.id) is None


async def test_upload_so_com_update_nao_envia_a_primeira_imagem_403(
    client, session, ator, conceder, token_ator, storage
):
    """Primeira imagem do tipo exige 'create'; 'update' não basta."""
    await conceder(ator, IMG_RESOURCE, 'update')
    user, trip = await _mk_trip(session)

    resp = await _upload(client, await token_ator(), trip.id)

    assert resp.status_code == HTTPStatus.FORBIDDEN
    assert resp.json()['message'] == f'Permissão negada: {IMG_RESOURCE}.create'
    assert storage.uploads == []
    assert await _registro(session, user.id) is None


async def test_upload_so_com_create_nao_substitui_403(
    client, session, ator, conceder, token_ator, storage
):
    """Substituir exige 'update'; 'create' não basta."""
    await conceder(ator, IMG_RESOURCE, 'create')
    existente = 'passaporte/1/atual.jpg'
    user, trip = await _mk_trip(session, passaporte_key=existente)
    storage.objetos[existente] = b'atual'

    resp = await _upload(client, await token_ator(), trip.id)

    assert resp.status_code == HTTPStatus.FORBIDDEN
    assert resp.json()['message'] == f'Permissão negada: {IMG_RESOURCE}.update'
    assert storage.uploads == []
    reg = await _registro(session, user.id)
    assert reg.passaporte_file_path == existente


async def test_upload_com_create_envia_a_primeira_imagem(
    client, session, ator, conceder, token_ator, storage
):
    await conceder(ator, IMG_RESOURCE, 'create')
    user, trip = await _mk_trip(session)

    resp = await _upload(client, await token_ator(), trip.id)

    assert resp.status_code == HTTPStatus.OK
    assert (await _registro(session, user.id)).passaporte_file_path


async def test_upload_com_update_substitui(
    client, session, ator, conceder, token_ator, storage
):
    await conceder(ator, IMG_RESOURCE, 'update')
    existente = 'passaporte/1/atual.jpg'
    user, trip = await _mk_trip(session, passaporte_key=existente)
    storage.objetos[existente] = b'atual'

    resp = await _upload(client, await token_ator(), trip.id)

    assert resp.status_code == HTTPStatus.OK
    reg = await _registro(session, user.id)
    assert reg.passaporte_file_path != existente
    assert existente not in storage.objetos


async def test_upload_tipo_decide_a_acao_exigida(
    client, session, ator, conceder, token_ator, storage
):
    """Com passaporte já enviado, a PRIMEIRA imagem de visto ainda é create."""
    await conceder(ator, IMG_RESOURCE, 'update')
    existente = 'passaporte/1/atual.jpg'
    user, trip = await _mk_trip(session, passaporte_key=existente)

    resp = await _upload(client, await token_ator(), trip.id, 'visa')

    assert resp.status_code == HTTPStatus.FORBIDDEN
    assert (await _registro(session, user.id)).visa_file_path is None


async def test_upload_sem_token_401(client, session):
    _, trip = await _mk_trip(session)

    resp = await client.post(
        f'{URL}{trip.id}/imagem/passaporte', files=_arquivo(_img())
    )

    assert resp.status_code == HTTPStatus.UNAUTHORIZED


async def test_upload_sem_org_ativa_400(
    client, session, token_sistema, storage
):
    user, trip = await _mk_trip(session)

    resp = await _upload(client, token_sistema, trip.id)

    assert resp.status_code == HTTPStatus.BAD_REQUEST
    assert storage.uploads == []
    assert await _registro(session, user.id) is None


# ── DELETE /{trip_id}/imagem/{tipo} ────────────────────────────────


async def _delete(client, token, trip_id, tipo='passaporte'):
    return await client.delete(
        f'{URL}{trip_id}/imagem/{tipo}', headers=_auth(token)
    )


async def test_delete_passaporte_zera_coluna_e_remove_do_bucket(
    client, session, token, storage
):
    chave = 'passaporte/1/atual.jpg'
    user, trip = await _mk_trip(session, passaporte_key=chave)
    storage.objetos[chave] = b'atual'

    resp = await _delete(client, token, trip.id)

    assert resp.status_code == HTTPStatus.OK
    assert resp.json()['message'] == 'Imagem removida com sucesso'
    reg = await _registro(session, user.id)
    assert reg is not None  # só a imagem sai, o registro fica
    assert reg.passaporte_file_path is None
    assert reg.passaporte == 'AB123456'
    assert storage.deletes == [(BUCKET, chave)]
    assert storage.objetos == {}
    assert resp.json()['data']['passaporte_url'] is None


async def test_delete_visa_zera_coluna_propria(
    client, session, token, storage
):
    visto = 'visa/1/visto.jpg'
    user, trip = await _mk_trip(session, visa_key=visto)
    storage.objetos[visto] = b'visto'

    resp = await _delete(client, token, trip.id, 'visa')

    assert resp.status_code == HTTPStatus.OK
    assert (await _registro(session, user.id)).visa_file_path is None
    assert storage.deletes == [(BUCKET, visto)]


async def test_delete_preserva_a_imagem_do_outro_tipo(
    client, session, token, storage
):
    pp, vv = 'passaporte/1/p.jpg', 'visa/1/v.jpg'
    user, trip = await _mk_trip(session, passaporte_key=pp, visa_key=vv)
    storage.objetos.update({pp: b'p', vv: b'v'})

    resp = await _delete(client, token, trip.id, 'passaporte')

    assert resp.status_code == HTTPStatus.OK
    reg = await _registro(session, user.id)
    assert reg.passaporte_file_path is None
    assert reg.visa_file_path == vv
    assert storage.objetos == {vv: b'v'}
    assert (
        resp.json()['data']['visa_url']
        == f'https://storage.test/{BUCKET}/{vv}'
    )


async def test_delete_tolera_falha_ao_remover_do_bucket(
    client, session, token, storage
):
    chave = 'passaporte/1/atual.jpg'
    user, trip = await _mk_trip(session, passaporte_key=chave)
    storage.falha_no_delete = True

    resp = await _delete(client, token, trip.id)

    assert resp.status_code == HTTPStatus.OK
    assert (await _registro(session, user.id)).passaporte_file_path is None


async def test_delete_tripulante_inexistente_404(client, token, storage):
    resp = await _delete(client, token, 999999)

    assert resp.status_code == HTTPStatus.NOT_FOUND
    assert resp.json()['message'] == 'Tripulante não encontrado'
    assert storage.deletes == []


async def test_delete_tripulante_inativo_404_e_preserva(
    client, session, token, storage
):
    chave = 'passaporte/1/atual.jpg'
    user, trip = await _mk_trip(
        session, trip_ativo=False, passaporte_key=chave
    )

    resp = await _delete(client, token, trip.id)

    assert resp.status_code == HTTPStatus.NOT_FOUND
    assert resp.json()['message'] == 'Tripulante não encontrado'
    assert (await _registro(session, user.id)).passaporte_file_path == chave
    assert storage.deletes == []


async def test_delete_cross_org_404_e_preserva(
    client, session, token, storage
):
    chave = 'passaporte/9/alheia.jpg'
    user, trip = await _mk_trip(session, uae='1gt', passaporte_key=chave)
    storage.objetos[chave] = b'alheia'

    resp = await _delete(client, token, trip.id)

    assert resp.status_code == HTTPStatus.NOT_FOUND
    assert resp.json()['message'] == 'Tripulante não encontrado'
    assert (await _registro(session, user.id)).passaporte_file_path == chave
    assert storage.objetos == {chave: b'alheia'}
    assert storage.deletes == []


async def test_delete_sem_registro_de_passaporte_404(
    client, session, token, storage
):
    _, trip = await _mk_trip(session)

    resp = await _delete(client, token, trip.id)

    assert resp.status_code == HTTPStatus.NOT_FOUND
    assert resp.json()['message'] == 'Passaporte não encontrado'
    assert storage.deletes == []


async def test_delete_sem_imagem_do_tipo_404_e_preserva_a_outra(
    client, session, token, storage
):
    vv = 'visa/1/v.jpg'
    user, trip = await _mk_trip(session, visa_key=vv)
    storage.objetos[vv] = b'v'

    resp = await _delete(client, token, trip.id, 'passaporte')

    assert resp.status_code == HTTPStatus.NOT_FOUND
    assert resp.json()['message'] == 'Imagem não encontrada'
    assert (await _registro(session, user.id)).visa_file_path == vv
    assert storage.deletes == []


async def test_delete_tipo_invalido_422(client, session, token, storage):
    _, trip = await _mk_trip(session, passaporte_key='passaporte/1/a.jpg')

    resp = await _delete(client, token, trip.id, 'cnh')

    assert resp.status_code == HTTPStatus.UNPROCESSABLE_ENTITY
    assert storage.deletes == []


async def test_delete_sem_permissao_403_e_preserva(
    client, session, token_sem_perm, storage
):
    chave = 'passaporte/1/atual.jpg'
    user, trip = await _mk_trip(session, passaporte_key=chave)
    storage.objetos[chave] = b'atual'

    resp = await _delete(client, token_sem_perm, trip.id)

    assert resp.status_code == HTTPStatus.FORBIDDEN
    assert (await _registro(session, user.id)).passaporte_file_path == chave
    assert storage.deletes == []


async def test_delete_so_com_update_403(
    client, session, ator, conceder, token_ator, storage
):
    """Remover exige 'delete'; 'update' não basta."""
    await conceder(ator, IMG_RESOURCE, 'update')
    chave = 'passaporte/1/atual.jpg'
    user, trip = await _mk_trip(session, passaporte_key=chave)

    resp = await _delete(client, await token_ator(), trip.id)

    assert resp.status_code == HTTPStatus.FORBIDDEN
    assert (await _registro(session, user.id)).passaporte_file_path == chave


async def test_delete_com_permissao_delete(
    client, session, ator, conceder, token_ator, storage
):
    await conceder(ator, IMG_RESOURCE, 'delete')
    chave = 'passaporte/1/atual.jpg'
    user, trip = await _mk_trip(session, passaporte_key=chave)

    resp = await _delete(client, await token_ator(), trip.id)

    assert resp.status_code == HTTPStatus.OK
    assert (await _registro(session, user.id)).passaporte_file_path is None


async def test_delete_sem_token_401(client, session):
    _, trip = await _mk_trip(session, passaporte_key='passaporte/1/a.jpg')

    resp = await client.delete(f'{URL}{trip.id}/imagem/passaporte')

    assert resp.status_code == HTTPStatus.UNAUTHORIZED


async def test_delete_sem_org_ativa_400(client, session, token_sistema):
    chave = 'passaporte/1/atual.jpg'
    user, trip = await _mk_trip(session, passaporte_key=chave)

    resp = await _delete(client, token_sistema, trip.id)

    assert resp.status_code == HTTPStatus.BAD_REQUEST
    assert (await _registro(session, user.id)).passaporte_file_path == chave
