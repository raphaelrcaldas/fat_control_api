from datetime import date
from decimal import Decimal

import pytest

from fcontrol_api.models.cegep.diarias import DiariaValor
from fcontrol_api.services.custos.referencias import (
    FaltaReferencia,
    ReferenciasAusentes,
    mensagens_faltas,
    nomes_cidades,
    resolver_referencia,
)


def _dv(id_, ini, fim, valor):
    d = DiariaValor(
        grupo_pg=3,
        grupo_cid=2,
        valor=Decimal(valor),
        data_inicio=ini,
        data_fim=fim,
    )
    d.id = id_
    return d


def test_resolve_vigencia_inclusiva_e_aberta():
    lista = [
        _dv(1, date(2025, 1, 1), date(2025, 12, 31), '300.00'),
        _dv(2, date(2026, 1, 1), None, '335.00'),
    ]
    assert resolver_referencia(date(2025, 12, 31), lista).id == 1
    ref = resolver_referencia(date(2030, 1, 1), lista)
    assert (ref.id, ref.valor) == (2, Decimal('335.00'))
    assert resolver_referencia(date(2024, 12, 31), lista) is None


def test_zero_e_referencia_valida():
    lista = [_dv(3, date(2026, 1, 1), None, '0.00')]
    assert resolver_referencia(date(2026, 5, 1), lista).valor == Decimal('0')


def test_mensagens_agrupam_periodos_consecutivos():
    faltas = [
        FaltaReferencia('as', 'd', 'diaria', date(2026, 10, d), 2408102, 5, 2)
        for d in (10, 11, 12, 15)
    ] + [FaltaReferencia('2t', 'g', 'soldo', date(2026, 10, 10))]
    msgs = mensagens_faltas(faltas, {2408102: 'NATAL-RN'})
    assert msgs == [
        '- Não há diária vigente para AS (grupo 5) em NATAL-RN '
        '(grupo de cidade 2) em 10/10/2026 a 12/10/2026, 15/10/2026',
        '- Não há soldo vigente para 2T em 10/10/2026',
    ]


def test_posto_sem_grupo_uma_mensagem():
    faltas = [
        FaltaReferencia('as', 'd', 'diaria', date(2026, 10, d), c, None, 2)
        for d in (10, 11)
        for c in (1, 2)
    ]
    assert mensagens_faltas(faltas, {}) == [
        '- O posto AS não tem grupo de diária cadastrado'
    ]


def test_excecao_deduplica_e_ordena():
    f = FaltaReferencia('2t', 'g', 'soldo', date(2026, 10, 10))
    exc = ReferenciasAusentes([f, f])
    assert exc.faltas == [f]


def test_cidade_sem_nome_usa_codigo():
    faltas = [FaltaReferencia('as', 'd', 'diaria', date(2026, 10, 1), 7, 5, 2)]
    assert mensagens_faltas(faltas, {}) == [
        '- Não há diária vigente para AS (grupo 5) em 7 '
        '(grupo de cidade 2) em 01/10/2026'
    ]


def test_faltas_com_none_misturado_ordenam_sem_erro():
    faltas = [
        FaltaReferencia('as', 'd', 'diaria', date(2026, 10, 1), 1, 5, None),
        FaltaReferencia('as', 'd', 'diaria', date(2026, 10, 1), 1, 5, 2),
        FaltaReferencia('as', 'd', 'soldo', date(2026, 10, 1)),
    ]
    assert len(mensagens_faltas(faltas, {})) == 3


def test_sit_nao_duplica_mensagem_de_diaria():
    faltas = [
        FaltaReferencia('as', sit, 'diaria', date(2026, 10, 1), 2408102, 5, 2)
        for sit in ('d', 'c')
    ]
    assert mensagens_faltas(faltas, {2408102: 'NATAL-RN'}) == [
        '- Não há diária vigente para AS (grupo 5) em NATAL-RN '
        '(grupo de cidade 2) em 01/10/2026'
    ]


def test_sit_nao_duplica_mensagem_de_soldo():
    faltas = [
        FaltaReferencia('2t', sit, 'soldo', date(2026, 10, 1))
        for sit in ('g', 'd')
    ]
    assert mensagens_faltas(faltas, {}) == [
        '- Não há soldo vigente para 2T em 01/10/2026'
    ]


def test_excecao_ordena_com_none_misturado():
    a = FaltaReferencia('as', 'd', 'diaria', date(2026, 10, 1), 1, 5, None)
    b = FaltaReferencia('as', 'd', 'diaria', date(2026, 10, 1), 1, 5, 2)
    exc = ReferenciasAusentes([b, a, b])
    assert exc.faltas == [a, b]


@pytest.mark.anyio
async def test_nomes_cidades(session):
    assert await nomes_cidades([1302603, None], session) == {
        1302603: 'MANAUS-AM'
    }
    assert await nomes_cidades([], session) == {}
