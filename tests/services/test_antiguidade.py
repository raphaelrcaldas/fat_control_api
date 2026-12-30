"""Regra de antiguidade (`services/antiguidade.py`), critério a critério."""

from datetime import date

import pytest
from sqlalchemy.future import select

from fcontrol_api.models.shared.users import User, UserPromo
from tests.factories import UserFactory

pytestmark = pytest.mark.anyio

ANO = {n: date(n, 1, 1) for n in range(1990, 2026)}


async def _ordem(session, *militares):
    """Grava na ordem dada e devolve os nomes por antiguidade.

    Cada militar é `(nome, campos, promocoes)`. O que não vem em `campos` é
    igual para todos, e o id segue a ordem de gravação.
    """
    nomes = {}
    for nome, campos, promocoes in militares:
        user = UserFactory(**{
            'p_g': '2s',
            'ult_promo': None,
            'ant_rel': None,
            'data_praca': None,
            **campos,
        })
        session.add(user)
        await session.flush()
        session.add_all(
            UserPromo(user_id=user.id, p_g=p_g, data_promo=ANO[ano])
            for p_g, ano in promocoes
        )
        await session.flush()
        nomes[user.id] = nome
    ids = await session.scalars(
        select(User.id).where(User.id.in_(nomes)).order_by(User.antiguidade)
    )
    return [nomes[i] for i in ids]


@pytest.mark.parametrize(
    ('segundo', 'primeiro'),
    [
        pytest.param(
            ({'p_g': '2s', 'ant_rel': 1}, [('2s', 2010)]),
            ({'p_g': '1s', 'ant_rel': 9}, [('1s', 2024)]),
            id='posto-atual-antes-de-tudo',
        ),
        pytest.param(
            ({'ant_rel': 1}, [('2s', 2021)]),
            ({'ant_rel': 9}, [('2s', 2020)]),
            id='ultima-promocao-mais-antiga',
        ),
        pytest.param(
            ({'ant_rel': 1}, [('2s', 2020), ('3s', 2015), ('cb', 2008)]),
            ({'ant_rel': 9}, [('2s', 2020), ('3s', 2014), ('cb', 2010)]),
            id='empate-na-ultima-decide-a-anterior',
        ),
        pytest.param(
            ({'ant_rel': 1}, [('2s', 2020), ('3s', 2015), ('cb', 2010)]),
            ({'ant_rel': 9}, [('2s', 2020), ('3s', 2015), ('cb', 2009)]),
            id='percorre-todo-o-historico',
        ),
        pytest.param(
            ({'ant_rel': 1}, [('2s', 2020)]),
            ({'ant_rel': 9}, [('2s', 2020), ('3s', 2015)]),
            id='historico-mais-curto-depois',
        ),
        pytest.param(
            ({'ult_promo': ANO[2021], 'ant_rel': 1}, []),
            ({'ant_rel': 9}, [('2s', 2020)]),
            id='sem-historico-vale-a-data-gravada-mais-nova',
        ),
        pytest.param(
            ({'ant_rel': 1}, [('2s', 2020)]),
            ({'ult_promo': ANO[2019], 'ant_rel': 9}, []),
            id='sem-historico-vale-a-data-gravada-mais-antiga',
        ),
        pytest.param(
            ({'ant_rel': 1, 'data_praca': ANO[1990]}, []),
            ({'ant_rel': 9}, [('2s', 2025)]),
            id='sem-nenhuma-data-de-promocao-depois',
        ),
        pytest.param(
            ({'ant_rel': 2, 'data_praca': ANO[1990]}, [('2s', 2020)]),
            ({'ant_rel': 1, 'data_praca': ANO[2000]}, [('2s', 2020)]),
            id='antiguidade-relativa-antes-da-praca',
        ),
        pytest.param(
            ({'ant_rel': None, 'data_praca': ANO[1990]}, [('2s', 2020)]),
            ({'ant_rel': 9}, [('2s', 2020)]),
            id='sem-antiguidade-relativa-depois',
        ),
        pytest.param(
            ({'data_praca': ANO[2001]}, [('2s', 2020)]),
            ({'data_praca': ANO[2000]}, [('2s', 2020)]),
            id='praca-mais-antiga',
        ),
        pytest.param(
            ({}, [('2s', 2020)]),
            ({'data_praca': ANO[2010]}, [('2s', 2020)]),
            id='sem-praca-depois',
        ),
    ],
)
async def test_criterios(session, segundo, primeiro):
    """O mais antigo é gravado por último: o id não ajuda o resultado."""
    assert await _ordem(
        session, ('segundo', *segundo), ('primeiro', *primeiro)
    ) == ['primeiro', 'segundo']


async def test_empate_total_decide_o_id(session):
    iguais = ({'ant_rel': 1, 'data_praca': ANO[2000]}, [('2s', 2020)])
    assert await _ordem(session, ('a', *iguais), ('b', *iguais)) == ['a', 'b']


async def test_posicao_acompanha_a_mudanca_e_nao_se_repete(session):
    """A posição é calculada na leitura e é única entre todos os usuários."""
    antigo = UserFactory(p_g='2s', ult_promo=ANO[2010])
    moderno = UserFactory(p_g='2s', ult_promo=ANO[2020])
    session.add_all([antigo, moderno])
    await session.flush()

    async def posicoes():
        await session.refresh(antigo)
        await session.refresh(moderno)
        return antigo.antiguidade, moderno.antiguidade

    antes = await posicoes()
    assert antes[0] < antes[1]
    moderno.p_g = '1s'
    await session.flush()
    depois = await posicoes()
    assert depois[1] < depois[0]

    linhas = await session.execute(select(User.id, User.antiguidade))
    todas = [linha.antiguidade for linha in linhas]
    assert sorted(todas) == list(range(1, len(todas) + 1))
