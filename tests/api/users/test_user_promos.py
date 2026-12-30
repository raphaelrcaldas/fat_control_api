"""
Testes para os endpoints de promoções de usuário:

- GET    /users/{user_id}/promocoes             (list_user_promos)
- POST   /users/{user_id}/promocoes             (create_user_promo)
- DELETE /users/{user_id}/promocoes/{promo_id}  (delete_user_promo)

A hierarquia de carreira é validada por validate_promo_hierarchy:
posto_grad.ant define a antiguidade (menor ant = graduação superior), e a
linha do tempo deve ser estritamente ascendente em graduação conforme a
data aumenta (ant deve diminuir).

Antiguidades usadas (do seed posto_grad): 3s=14, 2s=13, 1s=12.
"""

import asyncio
import json
from datetime import date, datetime, timedelta
from http import HTTPStatus
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.future import select

from fcontrol_api.models.security.logs import UserActionLog
from fcontrol_api.models.shared.users import User, UserPromo
from fcontrol_api.routers.users import create_user_promo, delete_user_promo
from fcontrol_api.schemas.users import UserPromoCreate
from tests.concorrencia import aguardar_lock, encerrar, pid
from tests.factories import UserFactory

pytestmark = pytest.mark.anyio


async def _add_promo(session, user_id, p_g, data_promo):
    """Insere uma promoção diretamente no banco (setup de cenário)."""
    promo = UserPromo(user_id=user_id, p_g=p_g, data_promo=data_promo)
    session.add(promo)
    await session.commit()
    await session.refresh(promo)
    return promo


# --------------------------------------------------------------------------
# GET /users/{user_id}/promocoes
# --------------------------------------------------------------------------


async def test_list_promos_empty(client, users, token):
    """Usuário sem histórico (dono) recebe lista vazia."""
    user, _ = users

    response = await client.get(
        f'/users/{user.id}/promocoes',
        headers={'Authorization': f'Bearer {token}'},
    )

    assert response.status_code == HTTPStatus.OK
    resp = response.json()
    assert resp['status'] == 'success'
    assert resp['data'] == []


async def test_list_promos_ordered_desc(client, session, users, token):
    """Promoções são retornadas da mais recente para a mais antiga."""
    user, _ = users
    await _add_promo(session, user.id, '3s', date(2018, 1, 1))
    await _add_promo(session, user.id, '2s', date(2020, 1, 1))
    await _add_promo(session, user.id, '1s', date(2022, 1, 1))

    response = await client.get(
        f'/users/{user.id}/promocoes',
        headers={'Authorization': f'Bearer {token}'},
    )

    assert response.status_code == HTTPStatus.OK
    data = response.json()['data']
    assert [p['data_promo'] for p in data] == [
        '2022-01-01',
        '2020-01-01',
        '2018-01-01',
    ]
    assert data[0]['p_g'] == '1s'
    assert data[0]['posto']['short'] == '1s'
    assert data[0]['user_id'] == user.id


async def test_list_promos_with_view_permission(
    client, session, users, user_with_view_permission, make_org_token
):
    """Quem tem user:view enxerga o histórico de outro usuário."""
    _, other_user = users
    await _add_promo(session, other_user.id, '2s', date(2020, 1, 1))
    token = await make_org_token(user_with_view_permission)

    response = await client.get(
        f'/users/{other_user.id}/promocoes',
        headers={'Authorization': f'Bearer {token}'},
    )

    assert response.status_code == HTTPStatus.OK
    assert len(response.json()['data']) == 1


async def test_list_promos_other_user_without_permission_forbidden(
    client, users, make_token
):
    """Sem ownership nem user:view, listar o histórico alheio dá 403."""
    user, other_user = users
    token = await make_token(user, ensure_role=False)

    response = await client.get(
        f'/users/{other_user.id}/promocoes',
        headers={'Authorization': f'Bearer {token}'},
    )

    assert response.status_code == HTTPStatus.FORBIDDEN


async def test_list_promos_user_not_found(client, token):
    """Listar promoções de usuário inexistente retorna 404."""
    response = await client.get(
        '/users/99999999/promocoes',
        headers={'Authorization': f'Bearer {token}'},
    )

    assert response.status_code == HTTPStatus.NOT_FOUND


async def test_list_promos_without_token(client, users):
    """Requisição sem token é rejeitada."""
    user, _ = users
    response = await client.get(f'/users/{user.id}/promocoes')

    assert response.status_code == HTTPStatus.UNAUTHORIZED


# --------------------------------------------------------------------------
# POST /users/{user_id}/promocoes
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ('dias', 'status'),
    [(0, HTTPStatus.CREATED), (1, HTTPStatus.BAD_REQUEST)],
)
async def test_create_promo_ate_hoje(
    client, users, user_with_update_permission, make_org_token, dias, status
):
    """A promoção de hoje entra; a de amanhã é recusada."""
    _, other_user = users
    token = await make_org_token(user_with_update_permission)
    hoje = datetime.now(ZoneInfo('America/Sao_Paulo')).date()

    response = await client.post(
        f'/users/{other_user.id}/promocoes',
        headers={'Authorization': f'Bearer {token}'},
        json={
            'p_g': '2s',
            'data_promo': (hoje + timedelta(days=dias)).isoformat(),
        },
    )

    assert response.status_code == status


async def test_create_promo_success(
    client, session, users, user_with_update_permission, make_org_token
):
    """Com user:update, cria promoção em histórico vazio."""
    _, other_user = users
    token = await make_org_token(user_with_update_permission)

    response = await client.post(
        f'/users/{other_user.id}/promocoes',
        headers={'Authorization': f'Bearer {token}'},
        json={'p_g': '2s', 'data_promo': '2022-01-01'},
    )

    assert response.status_code == HTTPStatus.CREATED
    resp = response.json()
    assert resp['status'] == 'success'
    data = resp['data']
    assert data['p_g'] == '2s'
    assert data['data_promo'] == '2022-01-01'
    assert data['user_id'] == other_user.id
    assert data['posto']['short'] == '2s'

    db_promo = await session.scalar(
        select(UserPromo).where(UserPromo.user_id == other_user.id)
    )
    assert db_promo is not None
    assert db_promo.p_g == '2s'


async def test_create_promo_valid_chain(
    client, users, user_with_update_permission, make_org_token
):
    """Sequência de graduações ascendentes ao longo do tempo é aceita."""
    _, other_user = users
    token = await make_org_token(user_with_update_permission)
    base = f'/users/{other_user.id}/promocoes'
    headers = {'Authorization': f'Bearer {token}'}

    for p_g, data_promo in (
        ('3s', '2018-01-01'),
        ('2s', '2020-01-01'),
        ('1s', '2022-01-01'),
    ):
        response = await client.post(
            base, headers=headers, json={'p_g': p_g, 'data_promo': data_promo}
        )
        assert response.status_code == HTTPStatus.CREATED


async def test_create_promo_user_not_found(
    client, user_with_update_permission, make_org_token
):
    """Criar promoção para usuário inexistente retorna 404."""
    token = await make_org_token(user_with_update_permission)

    response = await client.post(
        '/users/99999999/promocoes',
        headers={'Authorization': f'Bearer {token}'},
        json={'p_g': '2s', 'data_promo': '2022-01-01'},
    )

    assert response.status_code == HTTPStatus.NOT_FOUND


async def test_create_promo_without_permission(client, users, make_token):
    """Sem user:update, criar promoção dá 403."""
    user, other_user = users
    token = await make_token(user, ensure_role=False)

    response = await client.post(
        f'/users/{other_user.id}/promocoes',
        headers={'Authorization': f'Bearer {token}'},
        json={'p_g': '2s', 'data_promo': '2022-01-01'},
    )

    assert response.status_code == HTTPStatus.FORBIDDEN


async def test_create_promo_without_token(client, users):
    """Requisição sem token é rejeitada."""
    _, other_user = users
    response = await client.post(
        f'/users/{other_user.id}/promocoes',
        json={'p_g': '2s', 'data_promo': '2022-01-01'},
    )

    assert response.status_code == HTTPStatus.UNAUTHORIZED


async def test_create_promo_duplicate_grade_fails(
    client, session, users, user_with_update_permission, make_org_token
):
    """Graduação já presente no histórico é rejeitada."""
    _, other_user = users
    await _add_promo(session, other_user.id, '2s', date(2020, 1, 1))
    token = await make_org_token(user_with_update_permission)

    response = await client.post(
        f'/users/{other_user.id}/promocoes',
        headers={'Authorization': f'Bearer {token}'},
        json={'p_g': '2s', 'data_promo': '2023-01-01'},
    )

    assert response.status_code == HTTPStatus.BAD_REQUEST
    assert 'histórico' in response.json()['message'].lower()


async def test_create_promo_duplicate_date_fails(
    client, session, users, user_with_update_permission, make_org_token
):
    """Data já utilizada por outra promoção é rejeitada."""
    _, other_user = users
    await _add_promo(session, other_user.id, '3s', date(2020, 1, 1))
    token = await make_org_token(user_with_update_permission)

    response = await client.post(
        f'/users/{other_user.id}/promocoes',
        headers={'Authorization': f'Bearer {token}'},
        json={'p_g': '2s', 'data_promo': '2020-01-01'},
    )

    assert response.status_code == HTTPStatus.BAD_REQUEST
    assert 'data' in response.json()['message'].lower()


async def test_create_promo_violates_previous_fails(
    client, session, users, user_with_update_permission, make_org_token
):
    """Graduação inferior à promoção anterior na linha do tempo é rejeitada."""
    _, other_user = users
    # Anterior: 2s (ant 13) em 2020. Nova: 3s (ant 14) em 2022 -> rebaixa.
    await _add_promo(session, other_user.id, '2s', date(2020, 1, 1))
    token = await make_org_token(user_with_update_permission)

    response = await client.post(
        f'/users/{other_user.id}/promocoes',
        headers={'Authorization': f'Bearer {token}'},
        json={'p_g': '3s', 'data_promo': '2022-01-01'},
    )

    assert response.status_code == HTTPStatus.BAD_REQUEST
    assert 'anterior' in response.json()['message'].lower()


async def test_create_promo_violates_next_fails(
    client, session, users, user_with_update_permission, make_org_token
):
    """Graduação superior à promoção posterior na linha do tempo é vetada."""
    _, other_user = users
    # Posterior: 3s (ant 14) em 2024. Nova: 2s (ant 13) em 2022 -> supera.
    await _add_promo(session, other_user.id, '3s', date(2024, 1, 1))
    token = await make_org_token(user_with_update_permission)

    response = await client.post(
        f'/users/{other_user.id}/promocoes',
        headers={'Authorization': f'Bearer {token}'},
        json={'p_g': '2s', 'data_promo': '2022-01-01'},
    )

    assert response.status_code == HTTPStatus.BAD_REQUEST
    assert 'posterior' in response.json()['message'].lower()


# --------------------------------------------------------------------------
# DELETE /users/{user_id}/promocoes/{promo_id}
# --------------------------------------------------------------------------


async def test_delete_promo_success(
    client, session, users, user_with_update_permission, make_org_token
):
    """Com user:update, remove a promoção e ela some do banco."""
    _, other_user = users
    promo = await _add_promo(session, other_user.id, '2s', date(2020, 1, 1))
    token = await make_org_token(user_with_update_permission)

    response = await client.delete(
        f'/users/{other_user.id}/promocoes/{promo.id}',
        headers={'Authorization': f'Bearer {token}'},
    )

    assert response.status_code == HTTPStatus.OK
    assert response.json()['status'] == 'success'

    db_promo = await session.scalar(
        select(UserPromo).where(UserPromo.id == promo.id)
    )
    assert db_promo is None


async def test_delete_promo_not_found(
    client, users, user_with_update_permission, make_org_token
):
    """Remover promoção inexistente retorna 404."""
    _, other_user = users
    token = await make_org_token(user_with_update_permission)

    response = await client.delete(
        f'/users/{other_user.id}/promocoes/99999999',
        headers={'Authorization': f'Bearer {token}'},
    )

    assert response.status_code == HTTPStatus.NOT_FOUND


async def test_delete_promo_wrong_user_returns_not_found(
    client, session, users, user_with_update_permission, make_org_token
):
    """promo_id existe mas pertence a outro usuário -> 404 (filtro user+id)."""
    user, other_user = users
    promo = await _add_promo(session, other_user.id, '2s', date(2020, 1, 1))
    token = await make_org_token(user_with_update_permission)

    response = await client.delete(
        f'/users/{user.id}/promocoes/{promo.id}',
        headers={'Authorization': f'Bearer {token}'},
    )

    assert response.status_code == HTTPStatus.NOT_FOUND


async def test_delete_promo_without_permission(
    client, session, users, make_token
):
    """Sem user:update, remover promoção dá 403."""
    user, other_user = users
    promo = await _add_promo(session, other_user.id, '2s', date(2020, 1, 1))
    token = await make_token(user, ensure_role=False)

    response = await client.delete(
        f'/users/{other_user.id}/promocoes/{promo.id}',
        headers={'Authorization': f'Bearer {token}'},
    )

    assert response.status_code == HTTPStatus.FORBIDDEN


async def test_delete_promo_without_token(client, session, users):
    """Requisição sem token é rejeitada."""
    _, other_user = users
    promo = await _add_promo(session, other_user.id, '2s', date(2020, 1, 1))

    response = await client.delete(
        f'/users/{other_user.id}/promocoes/{promo.id}',
    )

    assert response.status_code == HTTPStatus.UNAUTHORIZED


# --------------------------------------------------------------------------
# User.ult_promo acompanha o histórico
# --------------------------------------------------------------------------


async def test_ult_promo_acompanha_o_historico(
    client, session, users, user_with_update_permission, make_org_token
):
    """Vale sempre a data mais recente, em qualquer ordem de lançamento e
    exclusão; sem histórico fica vazia. O posto atual não muda."""
    _, other_user = users
    p_g = other_user.p_g
    token = await make_org_token(user_with_update_permission)
    base = f'/users/{other_user.id}/promocoes'
    headers = {'Authorization': f'Bearer {token}'}
    ids = {}

    for posto, data_promo, esperado in (
        ('2s', '2020-01-01', date(2020, 1, 1)),
        ('3s', '2018-01-01', date(2020, 1, 1)),  # retroativa
        ('1s', '2022-01-01', date(2022, 1, 1)),
    ):
        response = await client.post(
            base,
            headers=headers,
            json={'p_g': posto, 'data_promo': data_promo},
        )
        assert response.status_code == HTTPStatus.CREATED
        ids[posto] = response.json()['data']['id']
        await session.refresh(other_user)
        assert other_user.ult_promo == esperado

    for posto, esperado in (
        ('1s', date(2020, 1, 1)),
        ('3s', date(2020, 1, 1)),
        ('2s', None),
    ):
        response = await client.delete(f'{base}/{ids[posto]}', headers=headers)
        assert response.status_code == HTTPStatus.OK
        await session.refresh(other_user)
        assert other_user.ult_promo == esperado

    assert other_user.p_g == p_g


async def test_promo_recusada_nao_altera_ult_promo(
    client, session, users, user_with_update_permission, make_org_token
):
    """Quem não tem histórico conserva a data antiga até o 1º lançamento."""
    _, other_user = users
    antes = other_user.ult_promo
    token = await make_org_token(user_with_update_permission)

    response = await client.post(
        f'/users/{other_user.id}/promocoes',
        headers={'Authorization': f'Bearer {token}'},
        json={'p_g': '2s', 'data_promo': '2999-01-01'},
    )

    assert response.status_code == HTTPStatus.BAD_REQUEST
    await session.refresh(other_user)
    assert other_user.ult_promo == antes


async def test_troca_de_ult_promo_fica_no_historico_do_cadastro(
    client, session, users, user_with_update_permission, make_org_token
):
    """Audita a data substituída; lançamento que não a muda não gera log."""
    _, other_user = users
    antes = other_user.ult_promo.isoformat()
    token = await make_org_token(user_with_update_permission)

    for p_g, data_promo in (('2s', '2020-01-01'), ('3s', '2005-01-01')):
        response = await client.post(
            f'/users/{other_user.id}/promocoes',
            headers={'Authorization': f'Bearer {token}'},
            json={'p_g': p_g, 'data_promo': data_promo},
        )
        assert response.status_code == HTTPStatus.CREATED

    logs = await session.scalars(
        select(UserActionLog).where(
            UserActionLog.resource == 'users',
            UserActionLog.resource_id == other_user.id,
        )
    )
    (log,) = logs.all()
    assert log.user_id == user_with_update_permission.id
    assert json.loads(log.before) == {'ult_promo': antes}
    assert json.loads(log.after) == {'ult_promo': '2020-01-01'}


async def test_promo_de_militar_de_outra_org_404(
    client, session, user_with_update_permission, make_org_token
):
    """Lançar e excluir são escopados à org ativa, sem tocar o cadastro."""
    alheio = UserFactory(unidade='1gt', ult_promo=date(2015, 1, 1))
    session.add(alheio)
    await session.commit()
    promo = await _add_promo(session, alheio.id, '2s', date(2020, 1, 1))
    token = await make_org_token(user_with_update_permission)
    base = f'/users/{alheio.id}/promocoes'
    headers = {'Authorization': f'Bearer {token}'}

    criar = await client.post(
        base, headers=headers, json={'p_g': '1s', 'data_promo': '2022-01-01'}
    )
    excluir = await client.delete(f'{base}/{promo.id}', headers=headers)

    assert criar.status_code == HTTPStatus.NOT_FOUND
    assert excluir.status_code == HTTPStatus.NOT_FOUND
    ids = await session.scalars(
        select(UserPromo.id).where(UserPromo.user_id == alheio.id)
    )
    assert ids.all() == [promo.id]
    await session.refresh(alheio)
    assert alheio.ult_promo == date(2015, 1, 1)


@pytest.fixture
async def militar_confirmado(session):
    """Militar com 2s em 2020 e 1s em 2022, visível a outras conexões."""
    engine = session.bind.engine
    async with AsyncSession(engine, expire_on_commit=False) as setup:
        user = UserFactory(unidade='11gt', ult_promo=date(2022, 1, 1))
        setup.add(user)
        await setup.flush()
        promos = [
            UserPromo(user_id=user.id, p_g=p_g, data_promo=data_promo)
            for p_g, data_promo in (
                ('2s', date(2020, 1, 1)),
                ('1s', date(2022, 1, 1)),
            )
        ]
        setup.add_all(promos)
        await setup.commit()
    yield engine, user, [p.id for p in promos]
    async with AsyncSession(engine) as limpeza:
        await limpeza.execute(
            delete(UserActionLog).where(UserActionLog.user_id == user.id)
        )
        await limpeza.execute(delete(User).where(User.id == user.id))
        await limpeza.commit()


@pytest.mark.parametrize('operacao', ['lancar', 'excluir'])
async def test_historico_do_mesmo_militar_e_serializado(
    militar_confirmado, operacao
):
    """Com A excluindo 1s/2022 sem confirmar, B espera A e só então lê o
    histórico; a data final corresponde ao que restou."""
    engine, user, (id_2s, id_1s) = militar_confirmado
    async with (
        AsyncSession(engine, expire_on_commit=False) as a,
        AsyncSession(engine, expire_on_commit=False) as b,
        AsyncSession(engine) as observer,
    ):
        militar = await a.scalar(
            select(User)
            .where(User.id == user.id)
            .with_for_update(key_share=True)
        )
        await a.execute(delete(UserPromo).where(UserPromo.id == id_1s))
        militar.ult_promo = date(2020, 1, 1)
        await a.flush()
        bloqueador, esperando = await pid(a), await pid(b)
        comum = {
            'user_id': user.id,
            'session': b,
            'active_org': '11gt',
            'user': user,
        }
        if operacao == 'lancar':
            escrita = create_user_promo(
                payload=UserPromoCreate(p_g='1s', data_promo=date(2021, 1, 1)),
                **comum,
            )
            esperado = date(2021, 1, 1)
        else:
            escrita = delete_user_promo(promo_id=id_2s, **comum)
            esperado = None
        tasks = [asyncio.create_task(escrita)]
        try:
            try:
                assert await aguardar_lock(
                    observer,
                    tasks[0],
                    pid=esperando,
                    bloqueador=bloqueador,
                    tabela='users',
                )
            finally:
                await a.commit()
            await tasks[0]
        finally:
            await encerrar(tasks)

    async with AsyncSession(engine) as check:
        final = await check.scalar(
            select(User.ult_promo).where(User.id == user.id)
        )
    assert final == esperado
