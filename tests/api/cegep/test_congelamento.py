"""Congelamento: missão com militar `c` em comissionamento fechado."""

from datetime import date, datetime, time, timedelta

import pytest

from fcontrol_api.services.custos.congelamento import missoes_congeladas
from tests.factories import (
    ComissFactory,
    FragMisFactory,
    UserFragFactory,
)

pytestmark = pytest.mark.anyio

HOJE = date.today()


async def _missao(session, afast=None, regres=None, uae='11gt'):
    afast = afast or HOJE + timedelta(days=5)
    regres = regres or HOJE + timedelta(days=8)
    missao = FragMisFactory(
        tipo_doc='om',
        tipo='adm',
        acrec_desloc=False,
        indenizavel=True,
        afast=datetime.combine(afast, time(8, 0)),
        regres=datetime.combine(regres, time(18, 0)),
        uae=uae,
    )
    session.add(missao)
    await session.flush()
    return missao


async def _comiss(session, user, status, uae='11gt'):
    comiss = ComissFactory(
        user_id=user.id,
        status=status,
        uae=uae,
        data_ab=HOJE,
        data_fc=HOJE + timedelta(days=30),
    )
    session.add(comiss)
    await session.flush()
    return comiss


async def _militar(session, missao, user, sit='c'):
    session.add(
        UserFragFactory(
            frag_id=missao.id, user_id=user.id, sit=sit, p_g=user.p_g
        )
    )
    await session.flush()


async def test_fechado_aparece(session, users):
    user, _ = users
    missao = await _missao(session)
    comiss = await _comiss(session, user, 'fechado')
    await _militar(session, missao, user)

    assert await missoes_congeladas([missao.id], session) == {
        missao.id: [comiss.id]
    }


async def test_aberto_nao_aparece(session, users):
    user, _ = users
    missao = await _missao(session)
    await _comiss(session, user, 'aberto')
    await _militar(session, missao, user)

    assert await missoes_congeladas([missao.id], session) == {}


async def test_outra_uae_nao_conta(session, users):
    user, _ = users
    missao = await _missao(session)
    await _comiss(session, user, 'fechado', uae='1gt')
    await _militar(session, missao, user)

    assert await missoes_congeladas([missao.id], session) == {}


async def test_sit_diferente_de_c_nao_conta(session, users):
    user, _ = users
    missao = await _missao(session)
    await _comiss(session, user, 'fechado')
    await _militar(session, missao, user, sit='d')

    assert await missoes_congeladas([missao.id], session) == {}


async def test_fora_da_janela_nao_conta(session, users):
    user, _ = users
    missao = await _missao(
        session,
        afast=HOJE + timedelta(days=29),
        regres=HOJE + timedelta(days=31),
    )
    await _comiss(session, user, 'fechado')
    await _militar(session, missao, user)

    assert await missoes_congeladas([missao.id], session) == {}


async def test_fronteira_inclusiva_da_data(session, users):
    user, _ = users
    # Comissionamento de HOJE a HOJE+30; afast às 08:00 do primeiro dia e
    # regres às 18:00 do último: dentro, porque a comparação é por data.
    missao = await _missao(
        session, afast=HOJE, regres=HOJE + timedelta(days=30)
    )
    comiss = await _comiss(session, user, 'fechado')
    await _militar(session, missao, user)

    assert await missoes_congeladas([missao.id], session) == {
        missao.id: [comiss.id]
    }


async def test_dois_c_um_fechado_um_aberto(session, users):
    fechado_user, aberto_user = users
    missao = await _missao(session)
    comiss_fechado = await _comiss(session, fechado_user, 'fechado')
    await _comiss(session, aberto_user, 'aberto')
    await _militar(session, missao, fechado_user)
    await _militar(session, missao, aberto_user)

    assert await missoes_congeladas([missao.id], session) == {
        missao.id: [comiss_fechado.id]
    }


async def test_lista_vazia_devolve_mapa_vazio(session):
    assert await missoes_congeladas([], session) == {}


async def test_varias_missoes_so_a_congelada(session, users):
    user, outro = users
    congelada = await _missao(session)
    livre = await _missao(session)
    comiss = await _comiss(session, user, 'fechado')
    await _militar(session, congelada, user)
    await _militar(session, livre, outro)

    assert await missoes_congeladas([congelada.id, livre.id], session) == {
        congelada.id: [comiss.id]
    }
