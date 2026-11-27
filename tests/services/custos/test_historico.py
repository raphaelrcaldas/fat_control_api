"""Histórico de recálculo: resumo dos totais e registro só se mudou."""

import copy

import pytest
from sqlalchemy import select

from fcontrol_api.models.cegep.custos import CustoHistorico
from fcontrol_api.services.custos.historico import (
    registrar_historico,
    totais_resumo,
)
from tests.factories import UserFactory
from tests.services.custos.helpers import calcular, pnt

pytestmark = pytest.mark.anyio


def _v1(valor, chave='pg_cp_sit_c', dias=2, diarias=0):
    """O v1 real: o bloco de totais só traz `total_valor`; dias e diárias
    vêm de `total_dias`/`total_diarias`, no nível da missão."""
    return {
        'totais_pg_sit': {chave: {'total_valor': valor}},
        'total_dias': dias,
        'total_diarias': diarias,
    }


def _v1_de(custos, chave='cp|c'):
    """O v1 equivalente ao total v2 (mesmo valor, dias e diárias)."""
    total = custos['totais'][chave]
    return _v1(
        float(total['total']),
        dias=total['dias'],
        diarias=float(total['diarias']),
    )


def _resumo(total, dias, diarias):
    return {'total': total, 'dias': dias, 'diarias': diarias}


def _resumo_de(custos, chave='cp|c'):
    total = custos['totais'][chave]
    return _resumo(total['total'], total['dias'], total['diarias'])


def _v1_sem_pernoites():
    return {'totais_pg_sit': {}, 'total_dias': 0}


def _v2_zerado(caches):
    return calcular([], [('cp', 'c')])


def _v2_com_valor(caches):
    return calcular([pnt(1, '2026-10-10', '2026-10-11')], [('cp', 'c')])


def _historico(session, missao_id):
    return session.scalars(
        select(CustoHistorico).where(CustoHistorico.missao_id == missao_id)
    )


def test_resumo_vazio():
    assert totais_resumo(None) == (None, {})
    assert totais_resumo({}) == (None, {})


def test_resumo_v1_converte_chave_e_valor():
    custos = {
        'totais_pg_sit': {
            'pg_cp_sit_c': {'total_valor': 167.5},
            'pg_3s_sit_g': {'total_valor': 0},
        }
    }
    assert totais_resumo(custos) == (
        1,
        {
            'cp|c': _resumo('167.50', 0, '0.0'),
            '3s|g': _resumo('0.00', 0, '0.0'),
        },
    )


def test_resumo_v1_le_dias_e_diarias_do_bloco_ou_do_total_da_missao():
    custos = {
        'totais_pg_sit': {
            'pg_cp_sit_c': {
                'total_valor': 95,
                'dias': 3,
                'diarias': 2.5,
            },
            'pg_3s_sit_c': {'total_valor': 10},
        },
        'total_dias': 1,
        'total_diarias': 0.5,
    }
    assert totais_resumo(custos) == (
        1,
        {
            'cp|c': _resumo('95.00', 3, '2.5'),
            '3s|c': _resumo('10.00', 1, '0.5'),
        },
    )


def test_resumo_v1_com_total_da_missao_malformado_pula_a_combinacao():
    custos = {
        'totais_pg_sit': {'pg_cp_sit_c': {'total_valor': 10}},
        'total_dias': 'abc',
    }
    assert totais_resumo(custos) == (1, {})


def test_resumo_v2_le_totais_em_texto(caches):
    custos = _v2_com_valor(caches)
    assert totais_resumo(custos) == (2, {'cp|c': _resumo_de(custos)})


@pytest.mark.parametrize(
    'totais_pg_sit',
    [
        None,
        [],
        'texto',
        {'pg_cp_sit_c': {'dias': 2}},
        {'pg_cp_sit_c': 'texto'},
        {'pg_cp_sit_c': None},
        {'pg_cp_sit_c': {'total_valor': None}},
        {'pg_cp_sit_c': {'total_valor': 'abc'}},
        {'pg_cp_sit_c': {'total_valor': -1}},
        {'pg_cp_sit_c': {'total_valor': True}},
        {'pg_cp_sit_c': {'total_valor': float('nan')}},
        {'chave_sem_padrao': {'total_valor': 10}},
    ],
)
def test_resumo_v1_malformado_nao_levanta(totais_pg_sit):
    versao, totais = totais_resumo({'totais_pg_sit': totais_pg_sit})
    assert versao == 1
    assert totais == {}


def test_resumo_v1_mantem_bloco_valido_e_pula_invalido():
    custos = {
        'totais_pg_sit': {
            'pg_cp_sit_c': {'total_valor': 10},
            'pg_3s_sit_c': {'total_valor': None},
        }
    }
    assert totais_resumo(custos) == (1, {'cp|c': _resumo('10.00', 0, '0.0')})


@pytest.mark.parametrize(
    'mutacao',
    [
        lambda c: c.pop('totais'),
        lambda c: c.__setitem__('totais', 'texto'),
        lambda c: c['totais']['cp|c'].__setitem__('total', 'abc'),
        lambda c: c['totais']['cp|c'].__setitem__('total', '999.00'),
        # Aritmética absurda: `InvalidOperation`, que não é `ValueError`.
        lambda c: c['totais']['cp|c'].__setitem__('total', '1E+30'),
        lambda c: c['_meta'].pop('versao_formula'),
        lambda c: c.__setitem__('_meta', None),
    ],
)
def test_resumo_v2_invalido_vira_vazio(caches, mutacao):
    custos = copy.deepcopy(_v2_com_valor(caches))
    mutacao(custos)
    assert totais_resumo(custos) == (None, {})


async def test_nao_insere_quando_totais_iguais(session, caches):
    custos = _v2_com_valor(caches)
    inseriu = await registrar_historico(
        session, 1, custos, copy.deepcopy(custos), 'formula', None
    )
    assert inseriu is False
    assert (await _historico(session, 1)).all() == []


def _v2_um_trecho(caches):
    """Uma diária (1 dia, 1.0 diária)."""
    return calcular([pnt(1, '2026-10-10', '2026-10-11')], [('cp', 'c')])


def _v2_duas_meias(caches):
    """Duas meias diárias: o mesmo total do trecho único, em 2 dias."""
    return calcular(
        [
            pnt(1, '2026-10-10', '2026-10-10', meia=True),
            pnt(2, '2026-10-11', '2026-10-11', meia=True),
        ],
        [('cp', 'c')],
    )


async def test_insere_quando_so_os_dias_mudam(session, caches):
    antes, depois = _v2_um_trecho(caches), _v2_duas_meias(caches)
    assert (
        antes['totais']['cp|c']['total'] == depois['totais']['cp|c']['total']
    )
    assert (
        antes['totais']['cp|c']['diarias']
        == (depois['totais']['cp|c']['diarias'])
    )
    assert antes['totais']['cp|c']['dias'] != depois['totais']['cp|c']['dias']

    inseriu = await registrar_historico(
        session, 20, antes, depois, 'edicao', None
    )

    assert inseriu is True
    linha = (await _historico(session, 20)).one()
    assert linha.totais_antes == {'cp|c': _resumo_de(antes)}
    assert linha.totais_depois == {'cp|c': _resumo_de(depois)}
    assert linha.totais_antes['cp|c']['dias'] == 1
    assert linha.totais_depois['cp|c']['dias'] == 2
    assert (
        linha.totais_antes['cp|c']['total']
        == (linha.totais_depois['cp|c']['total'])
    )


async def test_v1_real_com_os_mesmos_valores_do_v2_nao_insere(session, caches):
    """Dias e diárias inteiros no nível da missão (`total_dias: 2`,
    `total_diarias: 2`) contra o v2 de `'2.0'` diárias."""
    custos = calcular([pnt(1, '2026-10-10', '2026-10-12')], [('cp', 'c')])
    total = custos['totais']['cp|c']
    assert (total['dias'], total['diarias']) == (2, '2.0')
    v1 = _v1(float(total['total']), dias=2, diarias=2)

    inseriu = await registrar_historico(
        session, 23, v1, custos, 'formula', None
    )

    assert inseriu is False


async def test_missao_40_mesmo_total_e_dias_de_1_para_0_insere(
    session, caches
):
    """R$ 95,00 antes e depois, mas 1 dia vira 0: sai da meta de dias."""
    custos = calcular(
        [pnt(1, '2026-10-10', '2026-10-10', acrec=True)], [('cp', 'c')]
    )
    total = custos['totais']['cp|c']
    assert (total['total'], total['dias']) == ('95.00', 0)
    v1 = _v1(95.0, dias=1, diarias=0)

    inseriu = await registrar_historico(
        session, 24, v1, custos, 'formula', None
    )

    assert inseriu is True
    linha = (await _historico(session, 24)).one()
    assert linha.totais_antes == {'cp|c': _resumo('95.00', 1, '0.0')}
    assert linha.totais_depois == {'cp|c': _resumo('95.00', 0, '0.0')}


async def test_insere_quando_so_as_diarias_mudam(session, caches):
    custos = _v2_com_valor(caches)
    total = custos['totais']['cp|c']
    v1 = _v1(
        float(total['total']),
        dias=total['dias'],
        diarias=float(total['diarias']) + 0.5,
    )

    inseriu = await registrar_historico(
        session, 21, v1, custos, 'formula', None
    )

    assert inseriu is True
    linha = (await _historico(session, 21)).one()
    assert linha.totais_antes['cp|c']['dias'] == total['dias']
    assert linha.totais_antes['cp|c']['total'] == total['total']
    assert linha.totais_antes['cp|c']['diarias'] != total['diarias']


async def test_combinacao_ausente_vale_zero_em_total_dias_e_diarias(
    session, caches
):
    """Cache anterior sem a combinação: dias e diárias também valem zero,
    então uma combinação que aparece zerada não é mudança."""
    zerado = _v2_zerado(caches)
    outro = calcular([], [('cp', 'c'), ('3s', 'c')])
    inseriu = await registrar_historico(
        session, 22, zerado, outro, 'formula', None
    )
    assert inseriu is False


async def test_nao_insere_quando_ambos_vazios(session):
    inseriu = await registrar_historico(session, 1, None, {}, 'edicao', None)
    assert inseriu is False


async def test_insere_na_criacao(session, caches):
    custos = _v2_com_valor(caches)
    inseriu = await registrar_historico(
        session, 7, None, custos, 'edicao', None
    )
    assert inseriu is True
    linha = (await _historico(session, 7)).one()
    assert linha.versao_antes is None
    assert linha.totais_antes is None
    assert linha.versao_depois == 2
    assert linha.totais_depois == {'cp|c': _resumo_de(custos)}
    assert linha.origem == 'edicao'
    assert linha.criado_em is not None


async def test_criacao_zerada_insere(session, caches):
    inseriu = await registrar_historico(
        session, 11, None, _v2_zerado(caches), 'edicao', None
    )
    assert inseriu is True


async def test_insere_v1_para_v2_com_valor_diferente(session, caches):
    custos = _v2_com_valor(caches)
    inseriu = await registrar_historico(
        session, 8, _v1(1.5), custos, 'formula', None
    )
    assert inseriu is True
    linha = (await _historico(session, 8)).one()
    assert linha.versao_antes == 1
    assert linha.totais_antes == {'cp|c': _resumo('1.50', 2, '0.0')}
    assert linha.versao_depois == 2
    assert linha.totais_depois == {'cp|c': _resumo_de(custos)}


async def test_v1_para_v2_com_os_tres_iguais_nao_insere(session, caches):
    custos = _v2_com_valor(caches)
    inseriu = await registrar_historico(
        session, 9, _v1_de(custos), custos, 'formula', None
    )
    assert inseriu is False


async def test_v1_para_v2_mesmo_valor_com_dias_diferentes_insere(
    session, caches
):
    custos = _v2_com_valor(caches)
    total = custos['totais']['cp|c']
    v1 = _v1(
        float(total['total']),
        dias=total['dias'] + 1,
        diarias=float(total['diarias']),
    )
    inseriu = await registrar_historico(
        session, 16, v1, custos, 'formula', None
    )
    assert inseriu is True


async def test_v1_sem_pernoites_para_v2_zerado_nao_insere(session, caches):
    inseriu = await registrar_historico(
        session, 12, _v1_sem_pernoites(), _v2_zerado(caches), 'formula', None
    )
    assert inseriu is False
    assert (await _historico(session, 12)).all() == []


async def test_v1_sem_totais_para_v2_com_valor_insere(session, caches):
    custos = _v2_com_valor(caches)
    inseriu = await registrar_historico(
        session, 13, _v1_sem_pernoites(), custos, 'formula', None
    )
    assert inseriu is True
    linha = (await _historico(session, 13)).one()
    assert linha.totais_antes == {}
    assert linha.totais_depois == {'cp|c': _resumo_de(custos)}


async def test_remover_combinacao_com_total_detecta(session, caches):
    inseriu = await registrar_historico(
        session, 14, _v2_com_valor(caches), _v2_zerado(caches), 'formula', None
    )
    assert inseriu is True


async def test_v1_malformado_antes_nao_levanta(session, caches):
    inseriu = await registrar_historico(
        session,
        15,
        {'totais_pg_sit': {'pg_cp_sit_c': {'total_valor': None}}},
        _v2_zerado(caches),
        'formula',
        None,
    )
    assert inseriu is False


async def test_preenche_user_id(session, caches):
    user = UserFactory()
    session.add(user)
    await session.flush()
    await registrar_historico(
        session, 10, None, _v2_com_valor(caches), 'edicao', user.id
    )
    linha = (await _historico(session, 10)).one()
    assert linha.user_id == user.id


async def test_flush_false_deixa_a_linha_pendente(session, caches):
    custos = _v2_com_valor(caches)
    flushes = []
    original = session.sync_session.flush

    def flush_espiao(*args, **kwargs):
        flushes.append(1)
        return original(*args, **kwargs)

    session.sync_session.flush = flush_espiao
    try:
        inseriu = await registrar_historico(
            session, 8, None, custos, 'tarifa', None, flush=False
        )
        assert inseriu is True
        assert flushes == []
        assert any(
            isinstance(obj, CustoHistorico) and obj.missao_id == 8
            for obj in session.new
        )
    finally:
        del session.sync_session.flush
    await session.flush()
    assert len((await _historico(session, 8)).all()) == 1


async def test_registrar_nao_aborta_com_cache_v2_de_aritmetica_absurda(
    session, caches
):
    """Cache adulterado com total gigante vale resumo vazio: a missão
    continua regravável e o histórico registra a mudança."""
    custos = _v2_com_valor(caches)
    ruim = copy.deepcopy(custos)
    ruim['totais']['cp|c']['total'] = '1E+30'

    inseriu = await registrar_historico(
        session, 1, ruim, custos, 'formula', None
    )

    assert inseriu is True
    (linha,) = (await _historico(session, 1)).all()
    assert linha.versao_antes is None
    assert linha.totais_depois == {'cp|c': _resumo_de(custos)}
