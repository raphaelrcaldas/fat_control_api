"""PAOP: plano anual, seus subprogramas e as matrículas (/instrucao/paops).

Um plano por unidade por ano (uq uae+ano). O plano só aceita subprograma da
própria unidade, e a matrícula só aceita tripulante ativo da unidade **e da
função do subprograma**.
"""

import asyncio
from datetime import date
from http import HTTPStatus
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from fcontrol_api.models.instrucao.subprogramas import (
    Paop,
    PaopSubprograma,
    Subprograma,
    TripulanteSubprograma,
)
from fcontrol_api.models.shared.tripulantes import Tripulante
from fcontrol_api.models.shared.users import User
from fcontrol_api.routers.instrucao.paops import (
    delete_paop,
    set_item_tripulantes,
    set_paop_subprogramas,
)
from fcontrol_api.schemas.instrucao.paops import (
    PaopSubprogramasSet,
    PaopTripulantesSet,
)
from tests.concorrencia import aguardar_lock, encerrar, pid
from tests.factories import TripFactory, UserFactory

pytestmark = pytest.mark.anyio

URL = '/instrucao/paops/'


def _auth(token):
    return {'Authorization': f'Bearer {token}'}


async def _mk_subprograma(
    session, *, uae='11gt', codigo='SPFO-01', func='pil'
):
    subprograma = Subprograma(
        uae=uae,
        codigo=codigo,
        descricao=f'Subprograma {codigo}',
        tipo='Formação',
        func=func,
    )
    session.add(subprograma)
    await session.commit()
    return subprograma


async def _mk_trip(session, *, uae='11gt', func='pil', active=True):
    user = UserFactory(unidade=uae)
    session.add(user)
    await session.flush()
    trip = TripFactory(user_id=user.id, uae=uae, func=func)
    trip.active = active
    session.add(trip)
    await session.commit()
    return trip


@pytest.fixture
async def paop(client, token):
    resp = await client.post(URL, headers=_auth(token), json={'ano': 2026})
    assert resp.status_code == HTTPStatus.CREATED
    return resp.json()['data']


async def test_create_assume_ano_civil(paop):
    assert paop['data_ini'] == '2026-01-01'
    assert paop['data_fim'] == '2026-12-31'
    assert paop['status'] == 'rascunho'
    assert paop['total_subprogramas'] == 0


async def test_create_aceita_janela_propria(client, token):
    resp = await client.post(
        URL,
        headers=_auth(token),
        json={
            'ano': 2027,
            'data_ini': '2027-03-01',
            'data_fim': '2027-11-30',
            'status': 'vigente',
        },
    )
    assert resp.status_code == HTTPStatus.CREATED
    assert resp.json()['data']['data_ini'] == '2027-03-01'
    assert resp.json()['data']['status'] == 'vigente'


async def test_um_paop_por_ano(client, token, paop):
    resp = await client.post(URL, headers=_auth(token), json={'ano': 2026})
    assert resp.status_code == HTTPStatus.CONFLICT
    assert resp.json()['message'] == 'Já existe PAOP para 2026'


async def test_janela_invertida_recusada(client, token):
    resp = await client.post(
        URL,
        headers=_auth(token),
        json={
            'ano': 2028,
            'data_ini': '2028-12-01',
            'data_fim': '2028-02-01',
        },
    )
    assert resp.status_code == HTTPStatus.BAD_REQUEST


async def test_janela_invertida_no_update(client, token, paop):
    """Mesma regra do POST e mesmo status — a checagem mora na rota."""
    resp = await client.put(
        f'{URL}{paop["id"]}',
        headers=_auth(token),
        json={
            'data_ini': '2026-12-01',
            'data_fim': '2026-02-01',
            'status': 'vigente',
        },
    )
    assert resp.status_code == HTTPStatus.BAD_REQUEST


async def test_status_fora_da_lista_422(client, token):
    resp = await client.post(
        URL, headers=_auth(token), json={'ano': 2029, 'status': 'arquivado'}
    )
    assert resp.status_code == HTTPStatus.UNPROCESSABLE_ENTITY


async def test_update_cabecalho(client, token, paop):
    resp = await client.put(
        f'{URL}{paop["id"]}',
        headers=_auth(token),
        json={
            'data_ini': '2026-02-01',
            'data_fim': '2026-11-30',
            'status': 'encerrado',
        },
    )
    assert resp.status_code == HTTPStatus.OK

    detalhe = await client.get(f'{URL}{paop["id"]}', headers=_auth(token))
    assert detalhe.json()['data']['status'] == 'encerrado'
    assert detalhe.json()['data']['data_ini'] == '2026-02-01'


async def test_ciclo_subprogramas_e_matriculas(client, session, token, paop):
    sp = await _mk_subprograma(session)
    trip = await _mk_trip(session)

    incluir = await client.put(
        f'{URL}{paop["id"]}/subprogramas',
        headers=_auth(token),
        json={'subprograma_ids': [sp.id]},
    )
    assert incluir.status_code == HTTPStatus.OK

    detalhe = await client.get(f'{URL}{paop["id"]}', headers=_auth(token))
    itens = detalhe.json()['data']['subprogramas']
    assert len(itens) == 1
    assert itens[0]['subprograma']['codigo'] == 'SPFO-01'
    assert itens[0]['tripulantes'] == []
    item_id = itens[0]['id']

    matricular = await client.put(
        f'{URL}{paop["id"]}/subprogramas/{item_id}/tripulantes',
        headers=_auth(token),
        json={'trip_ids': [trip.id]},
    )
    assert matricular.status_code == HTTPStatus.OK

    detalhe = await client.get(f'{URL}{paop["id"]}', headers=_auth(token))
    matriculados = detalhe.json()['data']['subprogramas'][0]['tripulantes']
    assert [m['trip_id'] for m in matriculados] == [trip.id]
    assert matriculados[0]['trig'] == trip.trig

    listagem = await client.get(URL, headers=_auth(token))
    linha = next(p for p in listagem.json()['data'] if p['id'] == paop['id'])
    assert linha['total_subprogramas'] == 1
    assert linha['total_matriculas'] == 1

    desmatricular = await client.put(
        f'{URL}{paop["id"]}/subprogramas/{item_id}/tripulantes',
        headers=_auth(token),
        json={'trip_ids': []},
    )
    assert desmatricular.status_code == HTTPStatus.OK

    remover = await client.put(
        f'{URL}{paop["id"]}/subprogramas',
        headers=_auth(token),
        json={'subprograma_ids': []},
    )
    assert remover.status_code == HTTPStatus.OK

    detalhe = await client.get(f'{URL}{paop["id"]}', headers=_auth(token))
    assert detalhe.json()['data']['subprogramas'] == []


async def test_matricula_preserva_data_inclusao(client, session, token, paop):
    """Reenviar o conjunto não recria quem já estava matriculado."""
    sp = await _mk_subprograma(session)
    a = await _mk_trip(session)
    b = await _mk_trip(session)

    await client.put(
        f'{URL}{paop["id"]}/subprogramas',
        headers=_auth(token),
        json={'subprograma_ids': [sp.id]},
    )
    detalhe = await client.get(f'{URL}{paop["id"]}', headers=_auth(token))
    item_id = detalhe.json()['data']['subprogramas'][0]['id']

    await client.put(
        f'{URL}{paop["id"]}/subprogramas/{item_id}/tripulantes',
        headers=_auth(token),
        json={'trip_ids': [a.id]},
    )
    detalhe = await client.get(f'{URL}{paop["id"]}', headers=_auth(token))
    vinculo_a = detalhe.json()['data']['subprogramas'][0]['tripulantes'][0]

    await client.put(
        f'{URL}{paop["id"]}/subprogramas/{item_id}/tripulantes',
        headers=_auth(token),
        json={'trip_ids': [a.id, b.id]},
    )
    detalhe = await client.get(f'{URL}{paop["id"]}', headers=_auth(token))
    matriculados = detalhe.json()['data']['subprogramas'][0]['tripulantes']
    assert len(matriculados) == 2
    mantido = next(m for m in matriculados if m['trip_id'] == a.id)
    assert mantido['id'] == vinculo_a['id']


async def test_subprograma_de_outra_org_nao_entra(
    client, session, token, paop
):
    alheio = await _mk_subprograma(session, uae='1gt')

    resp = await client.put(
        f'{URL}{paop["id"]}/subprogramas',
        headers=_auth(token),
        json={'subprograma_ids': [alheio.id]},
    )
    assert resp.status_code == HTTPStatus.BAD_REQUEST
    assert resp.json()['message'] == 'Subprograma inexistente na organização'


@pytest.mark.parametrize(
    ('uae', 'func', 'active'),
    [
        ('1gt', 'pil', True),  # outra organização
        ('11gt', 'mc', True),  # função diferente da do subprograma
        ('11gt', 'pil', False),  # tripulante inativo
    ],
)
async def test_matricula_recusada(
    client, session, token, paop, uae, func, active
):
    sp = await _mk_subprograma(session)
    trip = await _mk_trip(session, uae=uae, func=func, active=active)

    await client.put(
        f'{URL}{paop["id"]}/subprogramas',
        headers=_auth(token),
        json={'subprograma_ids': [sp.id]},
    )
    detalhe = await client.get(f'{URL}{paop["id"]}', headers=_auth(token))
    item_id = detalhe.json()['data']['subprogramas'][0]['id']

    resp = await client.put(
        f'{URL}{paop["id"]}/subprogramas/{item_id}/tripulantes',
        headers=_auth(token),
        json={'trip_ids': [trip.id]},
    )
    assert resp.status_code == HTTPStatus.BAD_REQUEST


async def test_matriculado_que_saiu_do_criterio_nao_trava_o_item(
    client, session, token, paop
):
    """A regra vale para quem entra, não para quem já está.

    Tripulante matriculado e depois inativado continua no payload de
    reconciliação (o front pré-marca os atuais). Se a validação olhasse o
    conjunto inteiro, o item ficaria ineditável.
    """
    sp = await _mk_subprograma(session)
    veterano = await _mk_trip(session)
    novato = await _mk_trip(session)

    await client.put(
        f'{URL}{paop["id"]}/subprogramas',
        headers=_auth(token),
        json={'subprograma_ids': [sp.id]},
    )
    detalhe = await client.get(f'{URL}{paop["id"]}', headers=_auth(token))
    item_id = detalhe.json()['data']['subprogramas'][0]['id']

    await client.put(
        f'{URL}{paop["id"]}/subprogramas/{item_id}/tripulantes',
        headers=_auth(token),
        json={'trip_ids': [veterano.id]},
    )

    veterano.active = False
    session.add(veterano)
    await session.commit()

    resp = await client.put(
        f'{URL}{paop["id"]}/subprogramas/{item_id}/tripulantes',
        headers=_auth(token),
        json={'trip_ids': [veterano.id, novato.id]},
    )
    assert resp.status_code == HTTPStatus.OK

    detalhe = await client.get(f'{URL}{paop["id"]}', headers=_auth(token))
    matriculados = detalhe.json()['data']['subprogramas'][0]['tripulantes']
    assert {m['trip_id'] for m in matriculados} == {veterano.id, novato.id}


async def test_desmatricular_quem_saiu_do_criterio(
    client, session, token, paop
):
    sp = await _mk_subprograma(session)
    trip = await _mk_trip(session)

    await client.put(
        f'{URL}{paop["id"]}/subprogramas',
        headers=_auth(token),
        json={'subprograma_ids': [sp.id]},
    )
    detalhe = await client.get(f'{URL}{paop["id"]}', headers=_auth(token))
    item_id = detalhe.json()['data']['subprogramas'][0]['id']
    await client.put(
        f'{URL}{paop["id"]}/subprogramas/{item_id}/tripulantes',
        headers=_auth(token),
        json={'trip_ids': [trip.id]},
    )

    trip.func = 'mc'
    session.add(trip)
    await session.commit()

    resp = await client.put(
        f'{URL}{paop["id"]}/subprogramas/{item_id}/tripulantes',
        headers=_auth(token),
        json={'trip_ids': []},
    )
    assert resp.status_code == HTTPStatus.OK

    detalhe = await client.get(f'{URL}{paop["id"]}', headers=_auth(token))
    assert detalhe.json()['data']['subprogramas'][0]['tripulantes'] == []


async def test_remover_subprograma_com_matricula_409(
    client, session, token, paop
):
    sp = await _mk_subprograma(session)
    trip = await _mk_trip(session)

    await client.put(
        f'{URL}{paop["id"]}/subprogramas',
        headers=_auth(token),
        json={'subprograma_ids': [sp.id]},
    )
    detalhe = await client.get(f'{URL}{paop["id"]}', headers=_auth(token))
    item_id = detalhe.json()['data']['subprogramas'][0]['id']
    await client.put(
        f'{URL}{paop["id"]}/subprogramas/{item_id}/tripulantes',
        headers=_auth(token),
        json={'trip_ids': [trip.id]},
    )

    resp = await client.put(
        f'{URL}{paop["id"]}/subprogramas',
        headers=_auth(token),
        json={'subprograma_ids': []},
    )
    assert resp.status_code == HTTPStatus.CONFLICT
    assert 'SPFO-01' in resp.json()['message']


async def test_delete_paop_com_matricula_409(client, session, token, paop):
    sp = await _mk_subprograma(session)
    trip = await _mk_trip(session)

    await client.put(
        f'{URL}{paop["id"]}/subprogramas',
        headers=_auth(token),
        json={'subprograma_ids': [sp.id]},
    )
    detalhe = await client.get(f'{URL}{paop["id"]}', headers=_auth(token))
    item_id = detalhe.json()['data']['subprogramas'][0]['id']
    await client.put(
        f'{URL}{paop["id"]}/subprogramas/{item_id}/tripulantes',
        headers=_auth(token),
        json={'trip_ids': [trip.id]},
    )

    resp = await client.delete(f'{URL}{paop["id"]}', headers=_auth(token))
    assert resp.status_code == HTTPStatus.CONFLICT


async def test_delete_paop_vazio(client, token, paop):
    resp = await client.delete(f'{URL}{paop["id"]}', headers=_auth(token))
    assert resp.status_code == HTTPStatus.OK

    listagem = await client.get(URL, headers=_auth(token))
    assert listagem.json()['data'] == []


@pytest.fixture
async def paop_1gt(session):
    paop = Paop(
        uae='1gt',
        ano=2026,
        data_ini=date(2026, 1, 1),
        data_fim=date(2026, 12, 31),
        status='vigente',
    )
    session.add(paop)
    await session.commit()
    return paop


async def test_lista_nao_vaza_de_outra_org(client, token, paop_1gt):
    resp = await client.get(URL, headers=_auth(token))
    assert resp.json()['data'] == []


@pytest.mark.parametrize('metodo', ['get', 'put', 'delete'])
async def test_cross_org_404(client, token, paop_1gt, metodo):
    kwargs = {'headers': _auth(token)}
    if metodo == 'put':
        kwargs['json'] = {
            'data_ini': '2026-01-01',
            'data_fim': '2026-12-31',
            'status': 'encerrado',
        }

    resp = await getattr(client, metodo)(f'{URL}{paop_1gt.id}', **kwargs)
    assert resp.status_code == HTTPStatus.NOT_FOUND
    assert resp.json()['message'] == 'PAOP não encontrado'


async def test_set_subprogramas_cross_org_404(client, token, paop_1gt):
    resp = await client.put(
        f'{URL}{paop_1gt.id}/subprogramas',
        headers=_auth(token),
        json={'subprograma_ids': []},
    )
    assert resp.status_code == HTTPStatus.NOT_FOUND
    assert resp.json()['message'] == 'PAOP não encontrado'


async def test_item_de_outro_paop_404(client, session, token, paop, paop_1gt):
    """item_id existente, mas pendurado noutro plano — não é do meu PAOP."""
    sp = await _mk_subprograma(session)
    await client.put(
        f'{URL}{paop["id"]}/subprogramas',
        headers=_auth(token),
        json={'subprograma_ids': [sp.id]},
    )
    detalhe = await client.get(f'{URL}{paop["id"]}', headers=_auth(token))
    item_id = detalhe.json()['data']['subprogramas'][0]['id']

    resp = await client.put(
        f'{URL}{paop_1gt.id}/subprogramas/{item_id}/tripulantes',
        headers=_auth(token),
        json={'trip_ids': []},
    )
    assert resp.status_code == HTTPStatus.NOT_FOUND


@pytest.mark.parametrize(
    ('metodo', 'sufixo'),
    [('get', ''), ('post', ''), ('put', '1'), ('delete', '1')],
)
async def test_sem_permissao_403(client, token_sem_perm, metodo, sufixo):
    kwargs = {'headers': _auth(token_sem_perm)}
    if metodo == 'post':
        kwargs['json'] = {'ano': 2026}
    if metodo == 'put':
        kwargs['json'] = {
            'data_ini': '2026-01-01',
            'data_fim': '2026-12-31',
            'status': 'rascunho',
        }

    resp = await getattr(client, metodo)(f'{URL}{sufixo}', **kwargs)
    assert resp.status_code == HTTPStatus.FORBIDDEN


async def test_sem_token_401(client):
    resp = await client.get(URL)
    assert resp.status_code == HTTPStatus.UNAUTHORIZED


async def test_token_sistema_sem_org_400(client, token_sistema):
    """O PAOP é da unidade: sem org ativa a rota não tem o que listar."""
    resp = await client.get(URL, headers=_auth(token_sistema))
    assert resp.status_code == HTTPStatus.BAD_REQUEST


# --- O banco recusando: corridas que passam pelas checagens ---------------- #


async def test_ano_repetido_em_corrida_409(
    client, token, paop, session, monkeypatch
):
    """A checagem não vê o plano de outra requisição: quem recusa é a
    restrição do Postgres."""
    scalar_original = session.scalar
    cegadas = []

    async def checagem_cega(stmt, *args, **kwargs):
        if 'paops.ano =' in str(stmt):
            cegadas.append(stmt)
            return None
        return await scalar_original(stmt, *args, **kwargs)

    monkeypatch.setattr(session, 'scalar', checagem_cega)

    resp = await client.post(URL, headers=_auth(token), json={'ano': 2026})
    assert resp.status_code == HTTPStatus.CONFLICT
    assert resp.json()['message'] == 'Já existe PAOP para 2026'
    assert cegadas


async def test_subprograma_removido_no_meio_400(
    client, session, token, paop, monkeypatch
):
    """Some entre a validação e o commit: a FK recusa."""
    sp = await _mk_subprograma(session)
    sp_id = sp.id
    scalars_original = session.scalars
    removidos = []

    async def validar_e_remover(stmt, *args, **kwargs):
        resultado = await scalars_original(stmt, *args, **kwargs)
        if 'subprogramas.uae =' in str(stmt):
            validos = resultado.all()
            await session.execute(
                delete(Subprograma).where(Subprograma.id == sp_id)
            )
            removidos.extend(validos)
            return SimpleNamespace(all=lambda: validos)
        return resultado

    monkeypatch.setattr(session, 'scalars', validar_e_remover)

    resp = await client.put(
        f'{URL}{paop["id"]}/subprogramas',
        headers=_auth(token),
        json={'subprograma_ids': [sp_id]},
    )
    assert resp.status_code == HTTPStatus.BAD_REQUEST
    assert resp.json()['message'] == 'Subprograma inexistente na organização'
    assert removidos == [sp_id]


@pytest.mark.parametrize('rota', ['criar', 'subprogramas'])
async def test_outra_violacao_segue_como_erro(
    client, session, token, paop, monkeypatch, rota
):
    async def outra_violacao():
        raise IntegrityError('commit', {}, Exception('fk_qualquer'))

    monkeypatch.setattr(session, 'commit', outra_violacao)
    if rota == 'criar':
        metodo, url, corpo = 'post', URL, {'ano': 2030}
    else:
        metodo, url = 'put', f'{URL}{paop["id"]}/subprogramas'
        corpo = {'subprograma_ids': []}

    with pytest.raises(IntegrityError):
        await getattr(client, metodo)(url, headers=_auth(token), json=corpo)


@pytest.mark.parametrize('invalido', [0, -1, 2_147_483_648])
@pytest.mark.parametrize(
    ('metodo', 'caminho', 'corpo'),
    [
        ('get', '{}', None),
        (
            'put',
            '{}',
            {
                'data_ini': '2026-01-01',
                'data_fim': '2026-12-31',
                'status': 'vigente',
            },
        ),
        ('delete', '{}', None),
        ('put', '{}/subprogramas', {'subprograma_ids': []}),
        ('put', '{}/subprogramas/1/tripulantes', {'trip_ids': []}),
    ],
)
async def test_paop_id_fora_da_faixa_404(
    client, token, metodo, caminho, corpo, invalido
):
    kwargs = {'headers': _auth(token)}
    if corpo:
        kwargs['json'] = corpo

    resp = await getattr(client, metodo)(
        URL + caminho.format(invalido), **kwargs
    )
    assert resp.status_code == HTTPStatus.NOT_FOUND
    assert resp.json()['message'] == 'PAOP não encontrado'


@pytest.mark.parametrize('invalido', [0, -1, 2_147_483_648])
async def test_item_id_fora_da_faixa_404(client, token, paop, invalido):
    resp = await client.put(
        f'{URL}{paop["id"]}/subprogramas/{invalido}/tripulantes',
        headers=_auth(token),
        json={'trip_ids': []},
    )
    assert resp.status_code == HTTPStatus.NOT_FOUND
    assert resp.json()['message'] == 'Subprograma não encontrado neste PAOP'


# --- Gravação sobre leitura desatualizada ---------------------------------- #

MSG_SUBPROGRAMAS = (
    'Os subprogramas deste plano mudaram. Feche, abra de novo e revise.'
)
MSG_MATRICULAS = (
    'As matrículas deste subprograma mudaram. Feche, abra de novo e revise.'
)


async def _put_subprogramas(client, token, paop_id, ids, **extra):
    return await client.put(
        f'{URL}{paop_id}/subprogramas',
        headers=_auth(token),
        json={'subprograma_ids': ids, **extra},
    )


async def _put_tripulantes(client, token, paop_id, item_id, ids, **extra):
    return await client.put(
        f'{URL}{paop_id}/subprogramas/{item_id}/tripulantes',
        headers=_auth(token),
        json={'trip_ids': ids, **extra},
    )


async def _subprogramas_gravados(session, paop_id):
    return set(
        await session.scalars(
            select(PaopSubprograma.subprograma_id).where(
                PaopSubprograma.paop_id == paop_id
            )
        )
    )


async def _trips_gravados(session, item_id):
    return set(
        await session.scalars(
            select(TripulanteSubprograma.trip_id).where(
                TripulanteSubprograma.paop_subprograma_id == item_id
            )
        )
    )


@pytest.fixture
async def plano_com_dois(client, session, token, paop):
    """Plano com dois subprogramas: (paop_id, [sp_a, sp_b])."""
    ids = [
        (await _mk_subprograma(session, codigo=codigo)).id
        for codigo in ('SPFO-01', 'SPFO-02')
    ]
    resp = await _put_subprogramas(client, token, paop['id'], ids)
    assert resp.status_code == HTTPStatus.OK
    return paop['id'], ids


@pytest.fixture
async def item_com_dois(client, session, token, paop):
    """Item com dois matriculados: (paop_id, item_id, [trip_a, trip_b])."""
    sp = await _mk_subprograma(session)
    await _put_subprogramas(client, token, paop['id'], [sp.id])
    item_id = await session.scalar(
        select(PaopSubprograma.id).where(PaopSubprograma.paop_id == paop['id'])
    )
    ids = [(await _mk_trip(session)).id for _ in range(2)]
    resp = await _put_tripulantes(client, token, paop['id'], item_id, ids)
    assert resp.status_code == HTTPStatus.OK
    return paop['id'], item_id, ids


async def test_subprogramas_atuais_iguais_gravam(
    client, session, token, plano_com_dois
):
    paop_id, (a, b) = plano_com_dois

    resp = await _put_subprogramas(
        client, token, paop_id, [a], subprograma_ids_atuais=[b, a]
    )

    assert resp.status_code == HTTPStatus.OK
    assert await _subprogramas_gravados(session, paop_id) == {a}


@pytest.mark.parametrize('lidos', [[], [0], [0, 1, 2]])
async def test_subprogramas_atuais_divergentes_409(
    client, session, token, plano_com_dois, lidos
):
    """Vazio, parcial e com sobra. O id novo inválido não passa na frente."""
    paop_id, ids = plano_com_dois
    atuais = [ids[i] if i < len(ids) else 999999 for i in lidos]

    resp = await _put_subprogramas(
        client, token, paop_id, [999999], subprograma_ids_atuais=atuais
    )

    assert resp.status_code == HTTPStatus.CONFLICT
    assert resp.json()['message'] == MSG_SUBPROGRAMAS
    assert await _subprogramas_gravados(session, paop_id) == set(ids)


@pytest.mark.parametrize('extra', [{}, {'subprograma_ids_atuais': None}])
async def test_subprogramas_sem_atuais_grava(
    client, session, token, plano_com_dois, extra
):
    paop_id, _ = plano_com_dois

    resp = await _put_subprogramas(client, token, paop_id, [], **extra)

    assert resp.status_code == HTTPStatus.OK
    assert await _subprogramas_gravados(session, paop_id) == set()


async def test_tripulantes_atuais_iguais_gravam(
    client, session, token, item_com_dois
):
    paop_id, item_id, (a, b) = item_com_dois

    resp = await _put_tripulantes(
        client, token, paop_id, item_id, [a], trip_ids_atuais=[b, a]
    )

    assert resp.status_code == HTTPStatus.OK
    assert await _trips_gravados(session, item_id) == {a}


@pytest.mark.parametrize('lidos', [[], [0], [0, 1, 2]])
async def test_tripulantes_atuais_divergentes_409(
    client, session, token, item_com_dois, lidos
):
    paop_id, item_id, ids = item_com_dois
    atuais = [ids[i] if i < len(ids) else 999999 for i in lidos]

    resp = await _put_tripulantes(
        client, token, paop_id, item_id, [999999], trip_ids_atuais=atuais
    )

    assert resp.status_code == HTTPStatus.CONFLICT
    assert resp.json()['message'] == MSG_MATRICULAS
    assert await _trips_gravados(session, item_id) == set(ids)


@pytest.mark.parametrize('extra', [{}, {'trip_ids_atuais': None}])
async def test_tripulantes_sem_atuais_grava(
    client, session, token, item_com_dois, extra
):
    paop_id, item_id, _ = item_com_dois

    resp = await _put_tripulantes(client, token, paop_id, item_id, [], **extra)

    assert resp.status_code == HTTPStatus.OK
    assert await _trips_gravados(session, item_id) == set()


async def test_atuais_divergente_de_outra_org_segue_404(
    client, session, token, paop_1gt
):
    sp = await _mk_subprograma(session, uae='1gt')
    item = PaopSubprograma(paop_id=paop_1gt.id, subprograma_id=sp.id)
    session.add(item)
    await session.commit()

    plano = await _put_subprogramas(
        client, token, paop_1gt.id, [], subprograma_ids_atuais=[]
    )
    matriculas = await _put_tripulantes(
        client, token, paop_1gt.id, item.id, [], trip_ids_atuais=[999999]
    )

    assert plano.status_code == HTTPStatus.NOT_FOUND
    assert matriculas.status_code == HTTPStatus.NOT_FOUND


async def test_atuais_divergente_sem_permissao_403(
    session, client, token_sem_perm
):
    """Plano criado direto: `token` e `token_sem_perm` juntos se anulam."""
    sp = await _mk_subprograma(session)
    plano = Paop(
        uae='11gt',
        ano=2026,
        data_ini=date(2026, 1, 1),
        data_fim=date(2026, 12, 31),
    )
    session.add(plano)
    await session.flush()
    item = PaopSubprograma(paop_id=plano.id, subprograma_id=sp.id)
    session.add(item)
    await session.commit()

    subprogramas = await _put_subprogramas(
        client, token_sem_perm, plano.id, [], subprograma_ids_atuais=[]
    )
    matriculas = await _put_tripulantes(
        client,
        token_sem_perm,
        plano.id,
        item.id,
        [],
        trip_ids_atuais=[999999],
    )

    assert subprogramas.status_code == HTTPStatus.FORBIDDEN
    assert matriculas.status_code == HTTPStatus.FORBIDDEN


# --- Concorrência (sessões próprias, com commit) --------------------------- #


@pytest.fixture
async def concorrente(session):
    """Plano commitado, um item no 1º subprograma e dois tripulantes livres."""
    engine = session.bind.engine
    async with AsyncSession(engine, expire_on_commit=False) as s:
        subprogramas = [
            Subprograma(
                uae='11gt',
                codigo=codigo,
                descricao=codigo,
                tipo='Formação',
                func='pil',
            )
            for codigo in ('CONC-01', 'CONC-02', 'CONC-03')
        ]
        plano = Paop(
            uae='11gt',
            ano=2090,
            data_ini=date(2090, 1, 1),
            data_fim=date(2090, 12, 31),
        )
        users = [UserFactory(unidade='11gt') for _ in range(2)]
        s.add_all([*subprogramas, plano, *users])
        await s.flush()
        trips = [
            TripFactory(user_id=user.id, uae='11gt', func='pil')
            for user in users
        ]
        item = PaopSubprograma(
            paop_id=plano.id, subprograma_id=subprogramas[0].id
        )
        s.add_all([*trips, item])
        await s.commit()
        dados = {
            'paop': plano.id,
            'item': item.id,
            'sps': [sp.id for sp in subprogramas],
            'trips': [trip.id for trip in trips],
        }
        user_ids = [user.id for user in users]

    yield dados

    async with AsyncSession(engine) as s:
        # O plano leva itens e matrículas na cascata do banco.
        await s.execute(delete(Paop).where(Paop.id == dados['paop']))
        await s.execute(
            delete(Subprograma).where(Subprograma.id.in_(dados['sps']))
        )
        await s.execute(
            delete(Tripulante).where(Tripulante.id.in_(dados['trips']))
        )
        await s.execute(delete(User).where(User.id.in_(user_ids)))
        await s.commit()


async def _disputar(engine, primeira, segunda):
    """Roda `segunda` com `primeira` parada antes do commit.

    Exige que a segunda espere pela primeira e devolve o resultado dela.
    """
    async with (
        AsyncSession(engine) as a,
        AsyncSession(engine) as b,
        AsyncSession(engine) as observer,
    ):
        parada, liberar = asyncio.Event(), asyncio.Event()
        commit = a.commit

        async def commit_parado():
            await a.flush()
            parada.set()
            await liberar.wait()
            await commit()

        a.commit = commit_parado
        holder, waiter = await pid(a), await pid(b)
        tarefas = []
        try:
            tarefas.append(t1 := asyncio.create_task(primeira(a)))
            async with asyncio.timeout(10):
                await parada.wait()
            tarefas.append(t2 := asyncio.create_task(segunda(b)))
            esperou = await aguardar_lock(
                observer, t2, pid=waiter, bloqueador=holder
            )
            liberar.set()
            await t1
            assert esperou
            return await t2
        finally:
            await encerrar(tarefas)


def _gravar_plano(paop_id, ids, atuais):
    dados = PaopSubprogramasSet(
        subprograma_ids=ids, subprograma_ids_atuais=atuais
    )
    return lambda s: set_paop_subprogramas(paop_id, dados, s, '11gt')


def _gravar_matriculas(paop_id, item_id, ids, atuais):
    dados = PaopTripulantesSet(trip_ids=ids, trip_ids_atuais=atuais)
    return lambda s: set_item_tripulantes(paop_id, item_id, dados, s, '11gt')


async def test_gravacoes_simultaneas_de_subprogramas(session, concorrente):
    paop_id, (sp1, sp2, sp3) = concorrente['paop'], concorrente['sps']

    with pytest.raises(HTTPException) as erro:
        await _disputar(
            session.bind.engine,
            _gravar_plano(paop_id, [sp1, sp2], [sp1]),
            _gravar_plano(paop_id, [sp1, sp3], [sp1]),
        )

    assert erro.value.detail == MSG_SUBPROGRAMAS
    assert await _subprogramas_gravados(session, paop_id) == {sp1, sp2}


async def test_gravacoes_simultaneas_de_matriculas(session, concorrente):
    paop_id, item_id = concorrente['paop'], concorrente['item']
    a, b = concorrente['trips']

    with pytest.raises(HTTPException) as erro:
        await _disputar(
            session.bind.engine,
            _gravar_matriculas(paop_id, item_id, [a], []),
            _gravar_matriculas(paop_id, item_id, [b], []),
        )

    assert erro.value.detail == MSG_MATRICULAS
    assert await _trips_gravados(session, item_id) == {a}


@pytest.mark.parametrize('operacao', ['remover_item', 'excluir_plano'])
async def test_remocao_espera_matricula_em_andamento(
    session, concorrente, operacao
):
    """Sem esperar, a cascata apagaria a matrícula que acabou de entrar."""
    paop_id, item_id = concorrente['paop'], concorrente['item']
    trip_id = concorrente['trips'][0]
    remover = {
        'remover_item': _gravar_plano(paop_id, [], None),
        'excluir_plano': lambda s: delete_paop(paop_id, s, '11gt'),
    }[operacao]

    with pytest.raises(HTTPException) as erro:
        await _disputar(
            session.bind.engine,
            _gravar_matriculas(paop_id, item_id, [trip_id], []),
            remover,
        )

    assert erro.value.status_code == HTTPStatus.CONFLICT
    assert await _trips_gravados(session, item_id) == {trip_id}
