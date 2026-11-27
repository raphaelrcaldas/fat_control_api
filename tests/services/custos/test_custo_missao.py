"""Testes para custo_missao (leitura do cache v2 avaliado)."""

import logging

import pytest

from fcontrol_api.services.custos.leitura import custo_missao
from tests.services.custos.helpers import (
    CIDADE_GRUPO_2,
    CIDADE_SEM_GRUPO,
    avaliar,
    calcular,
    missao,
    pnt,
)

LOGGER = 'fcontrol_api.services.custos.leitura'


def _ler(p_g, sit, pernoites, custos, users=(('cp', 'c'),), **extra):
    """Avalia e lê: o caminho que o router percorre."""
    avaliacao = avaliar(
        custos, pernoites, users, acrec_desloc=extra.pop('acrec', False)
    )
    return custo_missao(p_g, sit, missao(pernoites, **extra), avaliacao)


@pytest.mark.parametrize('vazio', [{}, None, 'invalido'])
def test_missao_sem_custos_nem_pernoites_e_zero_valido(vazio):
    """Cache vazio sem pernoites é esperado: zeros sem alerta."""
    resultado = _ler('cp', 'c', [], vazio)

    assert resultado['dias'] == 0
    assert resultado['diarias'] == 0
    assert resultado['valor_total'] == 0
    assert resultado['qtd_ac'] == 0
    assert resultado['custo_inconsistente'] is False
    assert resultado['situacao_custo'] == 'ok'


def test_missao_sem_chave_custos_e_zero_valido():
    resultado = custo_missao('cp', 'c', {'pernoites': []}, avaliar({}, []))

    assert resultado['valor_total'] == 0
    assert resultado['custo_inconsistente'] is False


@pytest.mark.parametrize('vazio', [{}, None, 'invalido'])
def test_cache_vazio_com_pernoites_sinaliza_inconsistencia(vazio, caplog):
    """Cache vazio MAS com pernoites: recálculo pendente.

    Regra de segurança: em vez de produzir dinheiro errado, retorna zeros
    e marca `custo_inconsistente` para o frontend exibir o alerta.
    """
    pernoites = [
        pnt(1, '2026-10-10', '2026-10-12'),
        pnt(2, '2026-10-12', '2026-10-13'),
    ]
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        resultado = _ler('cp', 'c', pernoites, vazio)

    assert resultado['custo_inconsistente'] is True
    assert resultado['situacao_custo'] == 'estrutura_invalida'
    assert resultado['dias'] == 0
    assert resultado['diarias'] == 0
    assert resultado['valor_total'] == 0
    assert resultado['qtd_ac'] == 0
    assert 'cp|c' in caplog.text
    assert 'id=1' in caplog.text


def test_missao_com_custos_calculados(caches):
    """Missão com dois pernoites, acréscimo da missão e de um pernoite."""
    pernoites = [
        pnt(1, '2026-10-10', '2026-10-13'),
        pnt(
            2, '2026-10-13', '2026-10-15', acrec=True, cidade=CIDADE_SEM_GRUPO
        ),
    ]
    custos = calcular(pernoites, [('cp', 'c'), ('cb', 'c')], acrec_desloc=True)

    resultado = _ler(
        'cp', 'c', pernoites, custos, [('cp', 'c'), ('cb', 'c')], acrec=True
    )

    # 3 diárias de 425 + 2 de 335 + 95 do pernoite + 95 da missão
    assert resultado['dias'] == 5
    assert resultado['diarias'] == 5.0
    assert resultado['valor_total'] == 3 * 425 + 2 * 335 + 95 + 95
    assert resultado['qtd_ac'] == 2  # 1 da missão + 1 do pernoite 2
    assert resultado['custo_inconsistente'] is False
    assert resultado['situacao_custo'] == 'ok'

    pnt1, pnt2 = resultado['pernoites']
    assert pnt1['gp_cid'] == 1
    assert pnt1['custo'] == {
        'subtotal': 1275.0,
        'ac_desloc': 0.0,
        'vals': [{'valor': 425.0, 'qtd': 3.0}],
        'dias': 3,
    }
    assert pnt2['gp_cid'] == 3
    assert pnt2['custo']['subtotal'] == 2 * 335 + 95
    assert pnt2['custo']['ac_desloc'] == 95
    assert pnt2['custo']['vals'] == [{'valor': 335.0, 'qtd': 2.0}]
    assert pnt2['custo']['dias'] == 2


def test_combinacao_inexistente_no_cache_zera_tudo(caches, caplog):
    """Consulta de um pg+sit que o cache não cobre: zeros e alerta."""
    pernoites = [pnt(1, '2026-10-10', '2026-10-12')]
    custos = calcular(pernoites, [('cp', 'c')])

    with caplog.at_level(logging.WARNING, logger=LOGGER):
        resultado = _ler(
            'cb', 'c', pernoites, custos, users=[('cp', 'c'), ('cb', 'c')]
        )

    assert resultado['valor_total'] == 0
    assert resultado['dias'] == 0
    assert resultado['custo_inconsistente'] is True
    assert resultado['situacao_custo'] == 'estrutura_invalida'
    pnt1 = resultado['pernoites'][0]
    assert pnt1['custo']['subtotal'] == 0
    assert pnt1['custo']['vals'] == []
    assert pnt1['gp_cid'] == 1
    assert 'cb|c' in caplog.text


def test_combinacao_fora_do_conjunto_avaliado_e_inconsistente(caches):
    """pg+sit que nem consta na avaliação: usa a situação geral."""
    pernoites = [pnt(1, '2026-10-10', '2026-10-12')]
    custos = calcular(pernoites, [('cp', 'c')])

    resultado = _ler('br', 'c', pernoites, custos)

    assert resultado['valor_total'] == 0
    assert resultado['custo_inconsistente'] is True


def test_gratificacao_leitura_do_cache(caches):
    """Gratificação: 2% do soldo por dia, sem diárias nem acréscimo."""
    pernoites = [pnt(1, '2026-10-10', '2026-10-14', acrec=True)]
    custos = calcular(pernoites, [('cp', 'g')], acrec_desloc=True)

    resultado = _ler(
        'cp', 'g', pernoites, custos, users=[('cp', 'g')], acrec=True
    )

    assert resultado['dias'] == 5
    assert resultado['diarias'] == 0
    assert resultado['valor_total'] == 997.60
    assert resultado['qtd_ac'] == 0
    pnt1 = resultado['pernoites'][0]
    assert pnt1['custo']['subtotal'] == 997.60
    assert pnt1['custo']['ac_desloc'] == 0
    assert pnt1['custo']['vals'] == [{'valor': 199.52, 'qtd': 5}]
    assert pnt1['custo']['dias'] == 5


def test_acrescimo_so_nos_pernoites(caches):
    pernoites = [
        pnt(1, '2026-10-10', '2026-10-12', acrec=True),
        pnt(2, '2026-10-12', '2026-10-14', acrec=True),
    ]
    custos = calcular(pernoites, [('cp', 'c')])

    resultado = _ler('cp', 'c', pernoites, custos)

    assert resultado['qtd_ac'] == 2
    assert [p['custo']['ac_desloc'] for p in resultado['pernoites']] == [
        95,
        95,
    ]


def test_acrescimo_so_na_missao(caches):
    pernoites = [pnt(1, '2026-10-10', '2026-10-13')]
    custos = calcular(pernoites, [('cp', 'c')], acrec_desloc=True)

    resultado = _ler('cp', 'c', pernoites, custos, acrec=True)

    assert resultado['qtd_ac'] == 1
    assert resultado['valor_total'] == 3 * 425 + 95
    assert resultado['pernoites'][0]['custo']['ac_desloc'] == 0


def test_missao_tres_pernoites_de_grupos_diferentes(caches):
    """Cada pernoite lê o grupo da cidade e o subtotal do seu bloco."""
    pernoites = [
        pnt(1, '2026-10-10', '2026-10-12'),
        pnt(2, '2026-10-12', '2026-10-14', cidade=CIDADE_GRUPO_2),
        pnt(
            3, '2026-10-14', '2026-10-17', acrec=True, cidade=CIDADE_SEM_GRUPO
        ),
    ]
    custos = calcular(pernoites, [('cl', 'c')])

    resultado = _ler('cl', 'c', pernoites, custos, users=[('cl', 'c')])

    assert resultado['dias'] == 7
    assert resultado['diarias'] == 7.0
    assert resultado['valor_total'] == 2 * 510 + 2 * 450 + 3 * 395 + 95
    assert resultado['qtd_ac'] == 1
    p1, p2, p3 = resultado['pernoites']
    assert [p['gp_cid'] for p in (p1, p2, p3)] == [1, 2, 3]
    assert p1['custo']['subtotal'] == 1020
    assert p2['custo']['subtotal'] == 900
    assert p3['custo']['subtotal'] == 3 * 395 + 95
    assert p3['custo']['ac_desloc'] == 95


def test_pernoite_da_missao_ausente_do_cache_usa_padroes(caches):
    """Com hash conferindo isso é estrutura inválida; ainda assim a leitura
    de um pernoite sem bloco no cache não levanta e devolve os padrões."""
    pernoites = [pnt(1, '2026-10-10', '2026-10-12')]
    custos = calcular(pernoites, [('cp', 'c')])
    avaliacao = avaliar(custos, pernoites)
    mis = missao(pernoites)
    mis['pernoites'].append({'id': 2})

    resultado = custo_missao('cp', 'c', mis, avaliacao)

    assert resultado['pernoites'][0]['custo']['subtotal'] == 850
    pnt2 = resultado['pernoites'][1]
    assert pnt2['gp_cid'] == 3
    assert pnt2['custo'] == {
        'subtotal': 0,
        'ac_desloc': 0,
        'vals': [],
        'dias': 0,
    }


def test_dois_usuarios_consulta_separada(caches):
    pernoites = [pnt(1, '2026-10-10', '2026-10-12', cidade=CIDADE_SEM_GRUPO)]
    users = [('cp', 'c'), ('cb', 'c')]
    custos = calcular(pernoites, users)

    cp = _ler('cp', 'c', pernoites, custos, users)
    cb = _ler('cb', 'c', pernoites, custos, users)

    assert cp['valor_total'] == 670
    assert cp['pernoites'][0]['custo']['subtotal'] == 670
    assert cb['valor_total'] == 560
    assert cb['pernoites'][0]['custo']['subtotal'] == 560


def test_diarias_fracionadas_da_meia_diaria(caches):
    pernoites = [pnt(1, '2026-10-10', '2026-10-13', meia=True, acrec=True)]
    custos = calcular(pernoites, [('cp', 'c')], acrec_desloc=True)

    resultado = _ler('cp', 'c', pernoites, custos, acrec=True)

    assert resultado['dias'] == 4
    assert resultado['diarias'] == 3.5
    assert resultado['valor_total'] == 3.5 * 425 + 95 + 95
    assert resultado['qtd_ac'] == 2
    assert resultado['pernoites'][0]['custo']['vals'] == [
        {'valor': 425.0, 'qtd': 3.5}
    ]


def test_preserva_campos_originais(caches):
    pernoites = [pnt(1, '2026-10-10', '2026-10-12')]
    custos = calcular(pernoites, [('cp', 'c')])

    resultado = _ler(
        'cp',
        'c',
        pernoites,
        custos,
        nome_missao='Op Teste',
        localidade='Brasília',
    )

    assert resultado['dias'] == 2
    assert resultado['valor_total'] == 850
    assert resultado['nome_missao'] == 'Op Teste'
    assert resultado['localidade'] == 'Brasília'


def test_dados_alterados_mostra_o_valor_gravado_com_aviso(caches):
    """Hash divergente: o cache velho ainda é lido, mas sinalizado."""
    gravados = [pnt(1, '2026-10-10', '2026-10-12')]
    custos = calcular(gravados, [('cp', 'c')])
    editados = [pnt(1, '2026-10-10', '2026-10-15')]

    resultado = _ler('cp', 'c', editados, custos)

    assert resultado['situacao_custo'] == 'dados_alterados'
    assert resultado['custo_inconsistente'] is True
    assert resultado['valor_total'] == 850


def test_combinacao_nova_so_ela_fica_zerada(caches):
    """Militar incluído depois do cálculo: só a sua combinação zera."""
    pernoites = [pnt(1, '2026-10-10', '2026-10-12')]
    custos = calcular(pernoites, [('cp', 'c')])
    users = [('cp', 'c'), ('cb', 'c')]

    antigo = _ler('cp', 'c', pernoites, custos, users)
    novo = _ler('cb', 'c', pernoites, custos, users)

    assert antigo['situacao_custo'] == 'dados_alterados'
    assert antigo['valor_total'] == 850
    assert novo['situacao_custo'] == 'estrutura_invalida'
    assert novo['valor_total'] == 0
