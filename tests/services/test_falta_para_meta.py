"""Texto do que falta para a meta, na recusa do fechamento."""

from decimal import Decimal
from types import SimpleNamespace

from fcontrol_api.services.comis import falta_para_meta, meta_cumprida


def _comiss(dias_cumprir=None, valor_aj_ab=0, valor_aj_fc=0):
    return SimpleNamespace(
        dias_cumprir=dias_cumprir,
        valor_aj_ab=Decimal(str(valor_aj_ab)),
        valor_aj_fc=Decimal(str(valor_aj_fc)),
    )


def test_por_valor_mostra_os_centavos_que_o_percentual_esconde():
    """R$ 0,30 a menos arredonda para 100.0% e mesmo assim não fecha."""
    comiss = _comiss(valor_aj_ab='12000.00', valor_aj_fc='12000.00')

    assert not meta_cumprida(comiss, 0, '23999.70')
    assert falta_para_meta(comiss, 0, '23999.70') == (
        'faltam R$ 0,30 de R$ 24.000,00'
    )


def test_por_dias_mostra_os_dias_que_faltam():
    comiss = _comiss(dias_cumprir=93)

    assert falta_para_meta(comiss, 92, '0.00') == 'faltam 1 dia(s) de 93'


def test_dias_zerados_valem_como_meta_por_valor():
    comiss = _comiss(dias_cumprir=0, valor_aj_ab='100.00')

    assert falta_para_meta(comiss, 5, '40.00') == (
        'faltam R$ 60,00 de R$ 100,00'
    )


def test_meta_por_valor_nao_sofre_ruido_binario_de_float():
    """A soma da meta é feita em Decimal em `meta_cumprida`.

    20883.24 + 27244.61 em float dá 48127.850000000006; protege o serviço
    contra somar em float, não o tipo da coluna.
    """
    comiss = _comiss(valor_aj_ab='20883.24', valor_aj_fc='27244.61')

    assert meta_cumprida(comiss, 0, '48127.85')
