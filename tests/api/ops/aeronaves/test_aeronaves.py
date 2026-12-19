"""
Testes para os endpoints CRUD de Aeronaves (/ops/aeronaves/).

O escopo é multi-tenant: a org só enxerga/cadastra a frota dos projetos
que opera (via `tenant_projetos`). Nos testes, '11gt' opera o kc-390 (C8)
e o simulador dele (S8, projeto com `is_sim`), e '1gt' opera o c-130
(C1). As rotas de escrita exigem permissão na org ativa (token); as de
leitura bastam org ativa e usuário ativo (token_sem_perm).
"""

from http import HTTPStatus

import pytest
from sqlalchemy import select

from fcontrol_api.models.shared.aeronaves import Aeronave

pytestmark = pytest.mark.anyio


# ========================================
# POST /ops/aeronaves/ (Create)
# ========================================


async def test_create_aeronave_success(client, token):
    response = await client.post(
        '/ops/aeronaves/',
        headers={'Authorization': f'Bearer {token}'},
        json={
            'matricula': '2860',
            'active': True,
            'sit': 'DI',
            'projeto': 'C8',
        },
    )

    assert response.status_code == HTTPStatus.CREATED
    data = response.json()

    assert data['status'] == 'success'
    assert data['data']['matricula'] == '2860'
    assert data['data']['active'] is True
    assert data['data']['sit'] == 'DI'
    assert data['data']['projeto'] == 'C8'
    assert data['data']['proj']['modelo'] == 'kc-390'


@pytest.mark.parametrize('extra', [{}, {'is_sim': False}])
async def test_create_aeronave_projeto_de_simulador_sai_simulador(
    client, token, extra
):
    """`is_sim` vem do projeto: aeronave de S8 é simulador, com o campo
    ausente do corpo ou com `is_sim: False` (o corpo é ignorado)."""
    response = await client.post(
        '/ops/aeronaves/',
        headers={'Authorization': f'Bearer {token}'},
        json={'matricula': '2862', 'sit': 'DI', 'projeto': 'S8', **extra},
    )

    assert response.status_code == HTTPStatus.CREATED
    assert response.json()['data']['is_sim'] is True


async def test_create_aeronave_is_sim_do_corpo_ignorado(
    client, session, token
):
    """O `is_sim` do corpo não vale: aeronave de C8 nunca é simulador."""
    response = await client.post(
        '/ops/aeronaves/',
        headers={'Authorization': f'Bearer {token}'},
        json={
            'matricula': '2863',
            'sit': 'DI',
            'projeto': 'C8',
            'is_sim': True,
        },
    )

    assert response.status_code == HTTPStatus.CREATED
    assert response.json()['data']['is_sim'] is False
    gravada = await session.scalar(
        select(Aeronave).where(Aeronave.matricula == '2863')
    )
    assert gravada.is_sim is False


async def test_create_aeronave_with_obs(client, token):
    response = await client.post(
        '/ops/aeronaves/',
        headers={'Authorization': f'Bearer {token}'},
        json={
            'matricula': '2861',
            'active': True,
            'sit': 'DO',
            'obs': 'Restrição no radar',
            'projeto': 'C8',
        },
    )

    assert response.status_code == HTTPStatus.CREATED
    data = response.json()

    assert data['data']['obs'] == 'Restrição no radar'


async def test_create_aeronave_projeto_not_in_org_fails(client, token):
    """Projeto não operado pela org ativa não pode ser cadastrado (400).

    O token é de '11gt' (opera C8); C1 pertence a '1gt'.
    """
    response = await client.post(
        '/ops/aeronaves/',
        headers={'Authorization': f'Bearer {token}'},
        json={
            'matricula': '2862',
            'active': True,
            'sit': 'DI',
            'projeto': 'C1',
        },
    )

    assert response.status_code == HTTPStatus.BAD_REQUEST
    data = response.json()
    assert data['message'] == 'Projeto não disponível para a organização'


async def test_create_aeronave_duplicate_matricula_fails(
    client, token, aeronave
):
    response = await client.post(
        '/ops/aeronaves/',
        headers={'Authorization': f'Bearer {token}'},
        json={
            'matricula': aeronave.matricula,
            'active': True,
            'sit': 'DI',
            'projeto': 'C8',
        },
    )

    assert response.status_code == HTTPStatus.CONFLICT
    data = response.json()
    assert data['message'] == 'Aeronave com esta matrícula já existe'


async def test_create_aeronave_corrida_responde_409(
    client, session, token, aeronave, monkeypatch
):
    """Dois POSTs simultâneos: o segundo passa pela checagem e viola a PK.

    A checagem de duplicata não é atômica com o INSERT. Aqui ela é cegada
    para a matrícula já gravada — o mesmo estado de quando o outro POST
    grava entre a checagem e o commit. Sem o `except IntegrityError`, 500.
    """
    scalar_original = session.scalar
    cegadas = []

    async def checagem_cega(stmt, *args, **kwargs):
        if 'aeronaves.matricula =' in str(stmt):
            cegadas.append(stmt)
            return None
        return await scalar_original(stmt, *args, **kwargs)

    monkeypatch.setattr(session, 'scalar', checagem_cega)
    # Fora do identity map, como o registro gravado por outra sessão: o
    # conflito chega pelo Postgres (IntegrityError), não pelo SQLAlchemy.
    session.expunge(aeronave)

    response = await client.post(
        '/ops/aeronaves/',
        headers={'Authorization': f'Bearer {token}'},
        json={
            'matricula': aeronave.matricula,
            'active': False,
            'sit': 'IN',
            'projeto': 'C8',
        },
    )

    assert response.status_code == HTTPStatus.CONFLICT
    # Não dá para conferir aqui que a primeira aeronave sobreviveu: o client
    # de teste compartilha a sessão da fixture, e o rollback do handler
    # desfaz a transação inteira do teste. Em produção cada requisição tem a
    # sua sessão.
    assert response.json()['message'] == (
        'Aeronave com esta matrícula já existe'
    )
    # Sem isto, uma checagem reescrita escaparia do filtro e o 409 viria do
    # caminho sequencial — verde mesmo sem o `except IntegrityError`.
    assert cegadas


async def test_create_aeronave_obs_vazia_grava_none(client, session, token):
    """`obs` em branco (formulário manda '') é gravada como NULL."""
    response = await client.post(
        '/ops/aeronaves/',
        headers={'Authorization': f'Bearer {token}'},
        json={
            'matricula': '2863',
            'active': True,
            'sit': 'DI',
            'obs': '',
            'projeto': 'C8',
        },
    )

    assert response.status_code == HTTPStatus.CREATED
    assert response.json()['data']['obs'] is None

    db_aeronave = await session.scalar(
        select(Aeronave).where(Aeronave.matricula == '2863')
    )
    assert db_aeronave.obs is None


async def test_create_aeronave_invalid_sit_fails(client, token):
    response = await client.post(
        '/ops/aeronaves/',
        headers={'Authorization': f'Bearer {token}'},
        json={
            'matricula': '2870',
            'active': True,
            'sit': 'X',
            'projeto': 'C8',
        },
    )

    assert response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY


async def test_create_aeronave_matricula_not_4_digits_fails(client, token):
    response = await client.post(
        '/ops/aeronaves/',
        headers={'Authorization': f'Bearer {token}'},
        json={
            'matricula': '123',
            'active': True,
            'sit': 'DI',
            'projeto': 'C8',
        },
    )

    assert response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY


async def test_create_aeronave_matricula_non_numeric_fails(client, token):
    response = await client.post(
        '/ops/aeronaves/',
        headers={'Authorization': f'Bearer {token}'},
        json={
            'matricula': 'ABCD',
            'active': True,
            'sit': 'DI',
            'projeto': 'C8',
        },
    )

    assert response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY


async def test_create_aeronave_without_permission_fails(
    client, token_sem_perm
):
    """Org ativa sem permissão de escrita não cadastra aeronave (403).

    `token_sem_perm` tem vínculo admin de Sistema (org None), que não satisfaz
    o escopo da org ativa '11gt' no permission_checker.
    """
    response = await client.post(
        '/ops/aeronaves/',
        headers={'Authorization': f'Bearer {token_sem_perm}'},
        json={
            'matricula': '2865',
            'active': True,
            'sit': 'DI',
            'projeto': 'C8',
        },
    )

    assert response.status_code == HTTPStatus.FORBIDDEN


async def test_create_aeronave_missing_active_org_fails(client, token_sistema):
    """Sem org ativa no token_sistema, criar aeronave responde 400."""
    response = await client.post(
        '/ops/aeronaves/',
        headers={'Authorization': f'Bearer {token_sistema}'},
        json={
            'matricula': '2880',
            'active': True,
            'sit': 'DI',
            'projeto': 'C8',
        },
    )

    assert response.status_code == HTTPStatus.BAD_REQUEST


async def test_create_aeronave_without_auth_fails(client):
    response = await client.post(
        '/ops/aeronaves/',
        json={
            'matricula': '2880',
            'active': True,
            'sit': 'DI',
            'projeto': 'C8',
        },
    )

    assert response.status_code == HTTPStatus.UNAUTHORIZED


# ========================================
# GET /ops/aeronaves/ (List)
# ========================================


async def test_list_aeronaves_success(client, token_sem_perm, aeronaves):
    response = await client.get(
        '/ops/aeronaves/',
        headers={'Authorization': f'Bearer {token_sem_perm}'},
    )

    assert response.status_code == HTTPStatus.OK
    data = response.json()

    assert data['status'] == 'success'
    assert data['total'] == 3
    assert len(data['data']) == 3


async def test_list_aeronaves_filter_by_sit(client, token_sem_perm, aeronaves):
    response = await client.get(
        '/ops/aeronaves/',
        headers={'Authorization': f'Bearer {token_sem_perm}'},
        params={'sit': 'DI'},
    )

    assert response.status_code == HTTPStatus.OK
    data = response.json()

    assert data['total'] == 1
    assert data['data'][0]['sit'] == 'DI'


async def test_list_aeronaves_filter_by_active(
    client, token_sem_perm, aeronaves
):
    response = await client.get(
        '/ops/aeronaves/',
        headers={'Authorization': f'Bearer {token_sem_perm}'},
        params={'active': 'true'},
    )

    assert response.status_code == HTTPStatus.OK
    data = response.json()

    assert data['total'] == 2
    assert all(a['active'] for a in data['data'])


@pytest.mark.parametrize(
    ('is_sim', 'esperadas'),
    [('true', {'2859'}), ('false', {'2850', '2851', '2852'})],
)
async def test_list_aeronaves_filter_by_is_sim_vem_do_projeto(
    client, session, token_sem_perm, aeronaves, is_sim, esperadas
):
    """`?is_sim=` filtra pela marca do projeto: só a de S8 é simulador."""
    session.add(
        Aeronave(
            matricula='2859', active=True, sit='DI', obs=None, projeto='S8'
        )
    )
    await session.commit()

    response = await client.get(
        '/ops/aeronaves/',
        headers={'Authorization': f'Bearer {token_sem_perm}'},
        params={'is_sim': is_sim},
    )

    assert response.status_code == HTTPStatus.OK
    data = response.json()
    assert {a['matricula'] for a in data['data']} == esperadas
    assert data['total'] == len(esperadas)
    assert all(a['is_sim'] is (is_sim == 'true') for a in data['data'])


async def test_list_aeronaves_empty(client, token_sem_perm):
    response = await client.get(
        '/ops/aeronaves/',
        headers={'Authorization': f'Bearer {token_sem_perm}'},
    )

    assert response.status_code == HTTPStatus.OK
    data = response.json()

    assert data['total'] == 0
    assert data['data'] == []


async def test_list_aeronaves_scoped_by_active_org(
    client, session, token_sem_perm, aeronaves
):
    """A frota de outro projeto/org não aparece na listagem da org ativa."""
    # Aeronave do projeto C1 (operado por '1gt', não por '11gt')
    outra = Aeronave(
        matricula='5000',
        active=True,
        sit='DI',
        obs=None,
        projeto='C1',
    )
    session.add(outra)
    await session.commit()

    response = await client.get(
        '/ops/aeronaves/',
        headers={'Authorization': f'Bearer {token_sem_perm}'},
    )

    assert response.status_code == HTTPStatus.OK
    data = response.json()

    # Só as 3 aeronaves C8 da org ativa; a C1 fica de fora
    assert data['total'] == 3
    matriculas = {a['matricula'] for a in data['data']}
    assert '5000' not in matriculas


async def test_list_aeronaves_missing_active_org_fails(client, token_sistema):
    response = await client.get(
        '/ops/aeronaves/',
        headers={'Authorization': f'Bearer {token_sistema}'},
    )

    assert response.status_code == HTTPStatus.BAD_REQUEST


@pytest.mark.parametrize(
    'url',
    ['/ops/aeronaves/', '/ops/aeronaves/projetos', '/ops/aeronaves/2850'],
)
async def test_get_aeronaves_usuario_inativo_fails(
    client, session, users, token_sem_perm, aeronave, url
):
    """Usuário desativado com token ainda válido não lê a frota (403).

    As leituras não têm gate de permissão (outras telas consomem a lista),
    mas passam por `get_current_user`, que recusa usuário inativo.
    """
    user, _ = users
    user.active = False
    await session.commit()

    response = await client.get(
        url,
        headers={'Authorization': f'Bearer {token_sem_perm}'},
    )

    assert response.status_code == HTTPStatus.FORBIDDEN
    assert response.json()['message'] == 'Usuário inativo'


# ========================================
# GET /ops/aeronaves/projetos (Projetos da org)
# ========================================


async def test_list_org_projetos_success(client, token_sem_perm):
    response = await client.get(
        '/ops/aeronaves/projetos',
        headers={'Authorization': f'Bearer {token_sem_perm}'},
    )

    assert response.status_code == HTTPStatus.OK
    data = response.json()

    assert data['status'] == 'success'
    assert data['data'] == [
        {'id_projeto': 'C8', 'modelo': 'kc-390', 'is_sim': False},
        {'id_projeto': 'S8', 'modelo': 'sim kc-390', 'is_sim': True},
    ]


# ========================================
# GET /ops/aeronaves/{matricula} (Detail)
# ========================================


async def test_get_aeronave_success(client, token_sem_perm, aeronave):
    response = await client.get(
        f'/ops/aeronaves/{aeronave.matricula}',
        headers={'Authorization': f'Bearer {token_sem_perm}'},
    )

    assert response.status_code == HTTPStatus.OK
    data = response.json()

    assert data['status'] == 'success'
    assert data['data']['matricula'] == aeronave.matricula


async def test_get_aeronave_not_found(client, token_sem_perm):
    response = await client.get(
        '/ops/aeronaves/9999',
        headers={'Authorization': f'Bearer {token_sem_perm}'},
    )

    assert response.status_code == HTTPStatus.NOT_FOUND


async def test_get_aeronave_other_org_not_found(
    client, session, token_sem_perm
):
    """Aeronave de projeto de outra org é invisível (404)."""
    outra = Aeronave(
        matricula='5001',
        active=True,
        sit='DI',
        obs=None,
        projeto='C1',
    )
    session.add(outra)
    await session.commit()

    response = await client.get(
        '/ops/aeronaves/5001',
        headers={'Authorization': f'Bearer {token_sem_perm}'},
    )

    assert response.status_code == HTTPStatus.NOT_FOUND


# ========================================
# PUT /ops/aeronaves/{matricula} (Update)
# ========================================


async def test_update_aeronave_success(client, token, aeronave):
    response = await client.put(
        f'/ops/aeronaves/{aeronave.matricula}',
        headers={'Authorization': f'Bearer {token}'},
        json={'sit': 'IS', 'obs': 'Entrou em inspeção'},
    )

    assert response.status_code == HTTPStatus.OK
    data = response.json()

    assert data['status'] == 'success'
    assert data['data']['sit'] == 'IS'
    assert data['data']['obs'] == 'Entrou em inspeção'


async def test_update_aeronave_partial(client, token, aeronave):
    response = await client.put(
        f'/ops/aeronaves/{aeronave.matricula}',
        headers={'Authorization': f'Bearer {token}'},
        json={'active': False},
    )

    assert response.status_code == HTTPStatus.OK
    data = response.json()

    assert data['data']['active'] is False
    assert data['data']['sit'] == 'DI'


async def test_update_aeronave_projeto_imutavel(
    client, session, token, aeronave
):
    """O projeto é fixado no cadastro: enviá-lo no PUT responde 422.

    Com `tenant_projetos` N:M, trocar o projeto tiraria a aeronave da frota
    de outra org que opera o projeto antigo.
    """
    response = await client.put(
        f'/ops/aeronaves/{aeronave.matricula}',
        headers={'Authorization': f'Bearer {token}'},
        json={'projeto': 'C1'},
    )

    assert response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY

    await session.refresh(aeronave)
    assert aeronave.projeto == 'C8'


async def test_update_aeronave_is_sim_aceito_e_ignorado(
    client, session, token, aeronave
):
    """O client publicado ainda envia `is_sim`: 200, sem efeito. A marca é
    do projeto."""
    response = await client.put(
        f'/ops/aeronaves/{aeronave.matricula}',
        headers={'Authorization': f'Bearer {token}'},
        json={'is_sim': True},
    )

    assert response.status_code == HTTPStatus.OK
    assert response.json()['data']['is_sim'] is False
    await session.refresh(aeronave)
    assert aeronave.is_sim is False


async def test_update_aeronave_simulador_is_sim_false_ignorado(
    client, session, token
):
    """No sentido inverso: `is_sim: false` não tira a aeronave de S8 do
    simulador."""
    session.add(
        Aeronave(
            matricula='2859', active=True, sit='DI', obs=None, projeto='S8'
        )
    )
    await session.commit()

    response = await client.put(
        '/ops/aeronaves/2859',
        headers={'Authorization': f'Bearer {token}'},
        json={'is_sim': False, 'sit': 'DO'},
    )

    assert response.status_code == HTTPStatus.OK
    data = response.json()['data']
    assert (data['is_sim'], data['sit']) == (True, 'DO')


@pytest.mark.parametrize('campo', ['sit', 'active', 'is_sim'])
async def test_update_aeronave_campo_obrigatorio_nulo_fails(
    client, session, token, aeronave, campo
):
    """`null` explícito em coluna NOT NULL é 422, não 500 no commit."""
    response = await client.put(
        f'/ops/aeronaves/{aeronave.matricula}',
        headers={'Authorization': f'Bearer {token}'},
        json={campo: None},
    )

    assert response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY

    await session.refresh(aeronave)
    assert getattr(aeronave, campo) is not None


async def test_update_aeronave_obs_em_branco_grava_none(
    client, session, token, aeronaves
):
    """`obs` só com espaços é gravada como NULL."""
    com_obs = aeronaves[1]
    response = await client.put(
        f'/ops/aeronaves/{com_obs.matricula}',
        headers={'Authorization': f'Bearer {token}'},
        json={'obs': '   '},
    )

    assert response.status_code == HTTPStatus.OK
    assert response.json()['data']['obs'] is None

    await session.refresh(com_obs)
    assert com_obs.obs is None


async def test_update_aeronave_without_permission_fails(
    client, token_sem_perm, aeronave
):
    """Org ativa sem permissão de escrita não edita aeronave (403)."""
    response = await client.put(
        f'/ops/aeronaves/{aeronave.matricula}',
        headers={'Authorization': f'Bearer {token_sem_perm}'},
        json={'sit': 'IS'},
    )

    assert response.status_code == HTTPStatus.FORBIDDEN


async def test_update_aeronave_not_found(client, token):
    response = await client.put(
        '/ops/aeronaves/9999',
        headers={'Authorization': f'Bearer {token}'},
        json={'sit': 'DI'},
    )

    assert response.status_code == HTTPStatus.NOT_FOUND


async def test_update_aeronave_other_org_not_found(client, session, token):
    """Atualizar aeronave de projeto de outra org responde 404."""
    outra = Aeronave(
        matricula='5002',
        active=True,
        sit='DI',
        obs=None,
        projeto='C1',
    )
    session.add(outra)
    await session.commit()

    response = await client.put(
        '/ops/aeronaves/5002',
        headers={'Authorization': f'Bearer {token}'},
        json={'sit': 'IS'},
    )

    assert response.status_code == HTTPStatus.NOT_FOUND


async def test_update_aeronave_missing_active_org_fails(
    client, token_sistema, aeronave
):
    response = await client.put(
        f'/ops/aeronaves/{aeronave.matricula}',
        headers={'Authorization': f'Bearer {token_sistema}'},
        json={'sit': 'IS'},
    )

    assert response.status_code == HTTPStatus.BAD_REQUEST
