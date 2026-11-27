"""Testes de `resolver_referencia` (diária e soldo vigentes na data)."""

from datetime import date
from decimal import Decimal

from fcontrol_api.models.cegep.diarias import DiariaValor
from fcontrol_api.services.custos.referencias import (
    ReferenciaVigente,
    resolver_referencia,
)


def _valor(cache, grupo_pg, grupo_cid, data):
    return resolver_referencia(data, cache.get((grupo_pg, grupo_cid), []))


# --- diárias ---


def test_busca_valor_dentro_vigencia(valores_diarias_cache):
    """Retorna valor correto para data dentro do período."""
    ref = _valor(valores_diarias_cache, 3, 1, date(2026, 2, 1))
    assert ref.valor == Decimal('425.00')
    assert ref.id == valores_diarias_cache[(3, 1)][0].id


def test_busca_valor_grupo_pg_4_grupo_cid_3(valores_diarias_cache):
    """Retorna R$ 280 para praça em cidade grupo 3."""
    ref = _valor(valores_diarias_cache, 4, 3, date(2026, 2, 1))
    assert ref.valor == Decimal('280.00')


def test_none_para_grupo_inexistente(valores_diarias_cache):
    """Grupo ausente do cache: None (ausência), não zero."""
    assert _valor(valores_diarias_cache, 99, 99, date(2026, 2, 1)) is None


def test_none_para_data_anterior_vigencia():
    """Data anterior ao início da vigência: None."""
    cache = {(3, 1): [_faixa(1, '425.00', date(2025, 1, 1), None)]}
    assert _valor(cache, 3, 1, date(2024, 12, 31)) is None


def test_valor_zero_e_referencia_valida():
    """Diária zero é referência vigente, não ausência."""
    cache = {(3, 1): [_faixa(7, '0', date(2025, 1, 1), None)]}
    ref = _valor(cache, 3, 1, date(2026, 1, 1))
    assert ref == ReferenciaVigente(id=7, valor=Decimal('0'))


# --- Fronteiras de vigência (inclusividade das datas) ---


def _faixa(id_, valor, ini, fim):
    faixa = DiariaValor(
        grupo_pg=3,
        grupo_cid=1,
        valor=Decimal(valor),
        data_inicio=ini,
        data_fim=fim,
    )
    faixa.id = id_
    return faixa


def test_fronteira_data_inicio_inclusiva():
    """data == data_inicio retorna o valor (limite inferior inclusivo)."""
    cache = {
        (3, 1): [_faixa(1, '425.00', date(2025, 1, 1), date(2025, 12, 31))]
    }
    assert _valor(cache, 3, 1, date(2025, 1, 1)).valor == Decimal('425.00')


def test_fronteira_data_fim_inclusiva():
    """data == data_fim retorna o valor (limite superior inclusivo, <=)."""
    cache = {
        (3, 1): [_faixa(1, '425.00', date(2025, 1, 1), date(2025, 12, 31))]
    }
    assert _valor(cache, 3, 1, date(2025, 12, 31)).valor == Decimal('425.00')


def test_fronteira_dia_apos_data_fim_excluido():
    """data == data_fim + 1 não casa a faixa fechada -> None."""
    cache = {
        (3, 1): [_faixa(1, '425.00', date(2025, 1, 1), date(2025, 12, 31))]
    }
    assert _valor(cache, 3, 1, date(2026, 1, 1)) is None


def test_multi_faixa_seleciona_correta_por_data():
    """Duas faixas fechadas adjacentes: cada data pega a faixa certa."""
    cache = {
        (3, 1): [
            _faixa(1, '400.00', date(2024, 1, 1), date(2024, 12, 31)),
            _faixa(2, '425.00', date(2025, 1, 1), date(2025, 12, 31)),
        ]
    }
    antiga = _valor(cache, 3, 1, date(2024, 6, 1))
    nova = _valor(cache, 3, 1, date(2025, 6, 1))
    assert (antiga.id, antiga.valor) == (1, Decimal('400.00'))
    assert (nova.id, nova.valor) == (2, Decimal('425.00'))
    # Última data da faixa antiga e primeira da nova (fronteiras)
    assert _valor(cache, 3, 1, date(2024, 12, 31)).id == 1
    assert _valor(cache, 3, 1, date(2025, 1, 1)).id == 2


# --- soldos ---


def test_busca_soldo_capitao(soldos_cache):
    """Retorna soldo correto para Capitão."""
    ref = resolver_referencia(date(2026, 2, 1), soldos_cache['cp'])
    assert ref.valor == Decimal('9976.00')
    assert ref.id == soldos_cache['cp'][0].id


def test_busca_soldo_cabo(soldos_cache):
    """Retorna soldo correto para Cabo."""
    ref = resolver_referencia(date(2026, 2, 1), soldos_cache['cb'])
    assert ref.valor == Decimal('2869.00')


def test_soldo_none_pg_inexistente(soldos_cache):
    """PG fora do cache: None."""
    assert resolver_referencia(
        date(2026, 2, 1), soldos_cache.get('xx', [])
    ) is (None)


def test_soldo_none_antes_da_vigencia(soldos_cache):
    """O cache de soldos vale desde 2026-01-01."""
    assert resolver_referencia(date(2025, 12, 31), soldos_cache['cp']) is None
