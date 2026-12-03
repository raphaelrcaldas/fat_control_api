"""
Testes para o endpoint DELETE /admin/soldos/{soldo_id}.

Este endpoint deleta um soldo existente.
Requer autenticacao.
"""

from datetime import date, datetime, time, timedelta
from http import HTTPStatus

import pytest
from sqlalchemy.future import select

from fcontrol_api.models.shared.posto_grad import Soldo
from tests.factories import (
    FragMisFactory,
    PernoiteFragFactory,
    SoldoFactory,
    UserFragFactory,
)

pytestmark = pytest.mark.anyio


async def test_delete_soldo_success(client, session, token_sistema, soldos):
    """Testa delecao de soldo com sucesso."""
    soldo = soldos[0]
    soldo_id = soldo.id

    response = await client.delete(
        f'/admin/soldos/{soldo_id}',
        headers={'Authorization': f'Bearer {token_sistema}'},
    )

    assert response.status_code == HTTPStatus.OK
    assert 'deletado com sucesso' in response.json()['message']

    # Verifica no banco
    db_soldo = await session.scalar(select(Soldo).where(Soldo.id == soldo_id))
    assert db_soldo is None


async def test_delete_soldo_not_found(client, token_sistema):
    """Testa delecao de soldo inexistente."""
    response = await client.delete(
        '/admin/soldos/999999',
        headers={'Authorization': f'Bearer {token_sistema}'},
    )

    assert response.status_code == HTTPStatus.NOT_FOUND
    assert 'Soldo não encontrado' in response.json()['message']


async def test_delete_soldo_without_token(client, soldos):
    """Testa que requisicao sem token_sistema falha."""
    soldo = soldos[0]

    response = await client.delete(f'/admin/soldos/{soldo.id}')

    assert response.status_code == HTTPStatus.UNAUTHORIZED


async def test_delete_soldo_blocked_by_missao_grat(
    client, session, token_sistema, users
):
    """Testa que nao pode deletar soldo com missao sit=g."""
    user, _ = users
    today = date.today()

    soldo = SoldoFactory(
        pg='cb',
        valor=3000.00,
        data_inicio=today - timedelta(days=30),
        data_fim=today + timedelta(days=30),
    )
    session.add(soldo)
    await session.flush()

    missao = FragMisFactory(
        tipo_doc='om',
        n_doc='9010',
        desc='Missao grat bloqueante',
        tipo='adm',
        afast=datetime.combine(today, time(8, 0)),
        regres=datetime.combine(today + timedelta(days=3), time(18, 0)),
        acrec_desloc=False,
        obs='',
        indenizavel=True,
    )
    session.add(missao)
    await session.flush()

    pernoite = PernoiteFragFactory(
        frag_id=missao.id,
        cidade_id=3550308,
        data_ini=today,
        data_fim=today + timedelta(days=3),
    )
    session.add(pernoite)

    user_frag = UserFragFactory(
        frag_id=missao.id,
        user_id=user.id,
        sit='g',
        p_g=soldo.pg,
    )
    session.add(user_frag)
    await session.commit()
    await session.refresh(soldo)

    response = await client.delete(
        f'/admin/soldos/{soldo.id}',
        headers={'Authorization': f'Bearer {token_sistema}'},
    )

    assert response.status_code == HTTPStatus.CONFLICT
    msg = response.json()['message']
    assert 'missões' in msg.lower() or 'gratificação' in msg.lower()


async def test_delete_soldo_allowed_with_missao_grat_de_outro_posto(
    client, session, token_sistema, users, soldos
):
    """Missao sit=g de outro posto nao bloqueia: o custo dela usa o soldo
    do posto do participante, nao o excluido."""
    user, _ = users
    today = date.today()

    # soldos[0] = cb (vigente, sem fim); soldos[1] = 2s (vigente)
    soldo_cb, soldo_2s = soldos[0], soldos[1]
    soldo_2s_id = soldo_2s.id

    missao = FragMisFactory(
        tipo_doc='om',
        n_doc='9013',
        desc='Missao grat de outro posto',
        tipo='adm',
        afast=datetime.combine(today, time(8, 0)),
        regres=datetime.combine(today + timedelta(days=3), time(18, 0)),
        acrec_desloc=False,
        obs='',
        indenizavel=True,
    )
    session.add(missao)
    await session.flush()

    session.add(
        PernoiteFragFactory(
            frag_id=missao.id,
            cidade_id=3550308,
            data_ini=today,
            data_fim=today + timedelta(days=3),
        )
    )
    session.add(
        UserFragFactory(
            frag_id=missao.id,
            user_id=user.id,
            sit='g',
            p_g=soldo_cb.pg,
        )
    )
    await session.commit()

    response = await client.delete(
        f'/admin/soldos/{soldo_2s_id}',
        headers={'Authorization': f'Bearer {token_sistema}'},
    )

    assert response.status_code == HTTPStatus.OK
    assert 'deletado com sucesso' in response.json()['message']

    session.expire_all()
    db_soldo = await session.scalar(
        select(Soldo).where(Soldo.id == soldo_2s_id)
    )
    assert db_soldo is None


async def test_delete_soldo_allowed_with_comiss_only(
    client, session, token_sistema, users
):
    """Testa que pode deletar soldo se so tem missao sit=c."""
    user, _ = users
    today = date.today()

    soldo = SoldoFactory(
        pg='cb',
        valor=3000.00,
        data_inicio=today - timedelta(days=30),
        data_fim=today + timedelta(days=30),
    )
    session.add(soldo)
    await session.flush()

    missao = FragMisFactory(
        tipo_doc='om',
        n_doc='9011',
        desc='Missao comiss',
        tipo='adm',
        afast=datetime.combine(today, time(8, 0)),
        regres=datetime.combine(today + timedelta(days=2), time(18, 0)),
        acrec_desloc=False,
        obs='',
        indenizavel=True,
    )
    session.add(missao)
    await session.flush()

    pernoite = PernoiteFragFactory(
        frag_id=missao.id,
        cidade_id=3550308,
        data_ini=today,
        data_fim=today + timedelta(days=2),
    )
    session.add(pernoite)

    user_frag = UserFragFactory(
        frag_id=missao.id,
        user_id=user.id,
        sit='c',
        p_g=user.p_g,
    )
    session.add(user_frag)
    await session.commit()
    await session.refresh(soldo)

    response = await client.delete(
        f'/admin/soldos/{soldo.id}',
        headers={'Authorization': f'Bearer {token_sistema}'},
    )

    assert response.status_code == HTTPStatus.OK


async def test_delete_soldo_allowed_outside_period(
    client, session, token_sistema, users
):
    """Testa que pode deletar soldo se missao esta fora."""
    user, _ = users
    today = date.today()

    soldo = SoldoFactory(
        pg='cb',
        valor=3000.00,
        data_inicio=today - timedelta(days=60),
        data_fim=today - timedelta(days=31),
    )
    session.add(soldo)
    await session.flush()

    missao = FragMisFactory(
        tipo_doc='om',
        n_doc='9012',
        desc='Missao futura',
        tipo='adm',
        afast=datetime.combine(today, time(8, 0)),
        regres=datetime.combine(today + timedelta(days=2), time(18, 0)),
        acrec_desloc=False,
        obs='',
        indenizavel=True,
    )
    session.add(missao)
    await session.flush()

    pernoite = PernoiteFragFactory(
        frag_id=missao.id,
        cidade_id=3550308,
        data_ini=today,
        data_fim=today + timedelta(days=2),
    )
    session.add(pernoite)

    user_frag = UserFragFactory(
        frag_id=missao.id,
        user_id=user.id,
        sit='g',
        p_g=user.p_g,
    )
    session.add(user_frag)
    await session.commit()
    await session.refresh(soldo)

    response = await client.delete(
        f'/admin/soldos/{soldo.id}',
        headers={'Authorization': f'Bearer {token_sistema}'},
    )

    assert response.status_code == HTTPStatus.OK
