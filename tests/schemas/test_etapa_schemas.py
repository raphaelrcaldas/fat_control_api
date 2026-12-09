"""
Testes para validacoes dos schemas de etapa.

Testa a validacao de posicoes de piloto duplicadas (1P, 2P, IN, AL)
nos schemas EtapaCreate, EtapaCreateNested, EtapaUpdateNested e EtapaUpdate,
e as regras dos especificos (REVO e Heavy/CDS).
"""

from datetime import date, time

import pytest
from freezegun import freeze_time
from pydantic import ValidationError

from fcontrol_api.schemas.estatistica.etapa import (
    EtapaCreate,
    EtapaCreateNested,
    EtapaUpdate,
    EtapaUpdateNested,
    HeavyCdsEtapaIn,
    RevoEtapaIn,
    TripEtapaIn,
    validar_data_etapa,
)

_BASE_ETAPA = dict(
    data=date(2025, 1, 1),
    origem='SBSP',
    destino='SBBR',
    dep=time(10, 0),
    arr=time(11, 30),
    tvoo=90,
    anv='KC30',
    pousos=1,
    sagem=False,
    parte1=True,
    obs=None,
)


def _trip(func_bordo: str, trip_id: int = 1) -> TripEtapaIn:
    return TripEtapaIn(trip_id=trip_id, func='pil', func_bordo=func_bordo)


# ---------------------------------------------------------------------------
# EtapaCreate
# ---------------------------------------------------------------------------


def test_etapa_create_sem_pilotos_aceita():
    EtapaCreate(missao_id=1, tripulantes=[], **_BASE_ETAPA)


def test_etapa_create_pilotos_distintos_aceita():
    trips = [_trip('1P', 1), _trip('2P', 2)]
    EtapaCreate(missao_id=1, tripulantes=trips, **_BASE_ETAPA)


def test_etapa_create_todos_pilotos_distintos_aceita():
    trips = [_trip('1P', 1), _trip('2P', 2), _trip('IN', 3), _trip('AL', 4)]
    EtapaCreate(missao_id=1, tripulantes=trips, **_BASE_ETAPA)


def test_etapa_create_1p_duplicado_rejeita():
    trips = [_trip('1P', 1), _trip('1P', 2)]
    with pytest.raises(ValidationError) as exc_info:
        EtapaCreate(missao_id=1, tripulantes=trips, **_BASE_ETAPA)
    assert 'Posição de piloto duplicada: 1P' in str(exc_info.value)


def test_etapa_create_2p_duplicado_rejeita():
    trips = [_trip('2P', 1), _trip('2P', 2)]
    with pytest.raises(ValidationError) as exc_info:
        EtapaCreate(missao_id=1, tripulantes=trips, **_BASE_ETAPA)
    assert 'Posição de piloto duplicada: 2P' in str(exc_info.value)


def test_etapa_create_in_duplicado_rejeita():
    trips = [_trip('IN', 1), _trip('IN', 2)]
    with pytest.raises(ValidationError) as exc_info:
        EtapaCreate(missao_id=1, tripulantes=trips, **_BASE_ETAPA)
    assert 'Posição de piloto duplicada: IN' in str(exc_info.value)


def test_etapa_create_al_duplicado_rejeita():
    trips = [_trip('AL', 1), _trip('AL', 2)]
    with pytest.raises(ValidationError) as exc_info:
        EtapaCreate(missao_id=1, tripulantes=trips, **_BASE_ETAPA)
    assert 'Posição de piloto duplicada: AL' in str(exc_info.value)


# ---------------------------------------------------------------------------
# EtapaCreateNested
# ---------------------------------------------------------------------------


def test_etapa_create_nested_duplicado_rejeita():
    trips = [_trip('1P', 1), _trip('1P', 2)]
    with pytest.raises(ValidationError) as exc_info:
        EtapaCreateNested(tripulantes=trips, **_BASE_ETAPA)
    assert 'Posição de piloto duplicada: 1P' in str(exc_info.value)


def test_etapa_create_nested_distintos_aceita():
    trips = [_trip('1P', 1), _trip('2P', 2)]
    EtapaCreateNested(tripulantes=trips, **_BASE_ETAPA)


# ---------------------------------------------------------------------------
# EtapaUpdateNested
# ---------------------------------------------------------------------------


def test_etapa_update_nested_duplicado_rejeita():
    trips = [_trip('2P', 1), _trip('2P', 2)]
    with pytest.raises(ValidationError) as exc_info:
        EtapaUpdateNested(id=10, tripulantes=trips, **_BASE_ETAPA)
    assert 'Posição de piloto duplicada: 2P' in str(exc_info.value)


def test_etapa_update_nested_distintos_aceita():
    trips = [_trip('1P', 1), _trip('2P', 2)]
    EtapaUpdateNested(id=10, tripulantes=trips, **_BASE_ETAPA)


# ---------------------------------------------------------------------------
# EtapaUpdate (campos opcionais)
# ---------------------------------------------------------------------------


def test_etapa_update_sem_tripulantes_aceita():
    EtapaUpdate()


def test_etapa_update_pilotos_distintos_aceita():
    trips = [_trip('1P', 1), _trip('IN', 2)]
    EtapaUpdate(tripulantes=trips)


def test_etapa_update_duplicado_rejeita():
    trips = [_trip('IN', 1), _trip('IN', 2)]
    with pytest.raises(ValidationError) as exc_info:
        EtapaUpdate(tripulantes=trips)
    assert 'Posição de piloto duplicada: IN' in str(exc_info.value)


# ---------------------------------------------------------------------------
# Garantia: outras funcoes nao sao afetadas
# ---------------------------------------------------------------------------


def test_outras_funcoes_nao_sao_validadas():
    """Funcoes nao-piloto com func_bordo identico nao devem ser barradas."""
    trips = [
        TripEtapaIn(trip_id=1, func='mc', func_bordo='MC'),
        TripEtapaIn(trip_id=2, func='mc', func_bordo='MC'),
    ]
    EtapaCreate(missao_id=1, tripulantes=trips, **_BASE_ETAPA)


@pytest.mark.parametrize(
    ('schema', 'kwargs'),
    [
        (EtapaCreate, {**_BASE_ETAPA, 'missao_id': 1}),
        (EtapaCreateNested, _BASE_ETAPA),
        (EtapaUpdateNested, {**_BASE_ETAPA, 'id': 1}),
        (EtapaUpdate, {}),
    ],
)
@pytest.mark.parametrize('second_func', ['lm', 'ml'])
def test_tripulante_repetido_na_mesma_etapa_rejeita(
    schema, kwargs, second_func
):
    trips = [
        TripEtapaIn(trip_id=1, func='lm', func_bordo='LM'),
        TripEtapaIn(
            trip_id=1, func=second_func, func_bordo=second_func.upper()
        ),
    ]
    with pytest.raises(
        ValidationError, match='Tripulante repetido na mesma etapa'
    ):
        schema(tripulantes=trips, **kwargs)


# ---------------------------------------------------------------------------
# Especificos: REVO e Heavy/CDS
# ---------------------------------------------------------------------------


def test_revo_comb_transf_zero_rejeita():
    with pytest.raises(ValidationError):
        RevoEtapaIn(comb_transf=0)


def test_revo_comb_transf_positivo_aceita():
    RevoEtapaIn(comb_transf=1)


def test_heavy_cds_em_branco_aceita():
    HeavyCdsEtapaIn(tipo='cds', peso=0, dist=0, radial=0)


@pytest.mark.parametrize(('dist', 'radial'), [(100, 0), (0, 90)])
def test_heavy_cds_em_branco_com_ponto_de_impacto_rejeita(dist, radial):
    with pytest.raises(ValidationError) as exc_info:
        HeavyCdsEtapaIn(tipo='heavy', peso=0, dist=dist, radial=radial)
    assert 'deve ter dist e radial 0' in str(exc_info.value)


def test_heavy_cds_com_carga_sem_distancia_rejeita():
    with pytest.raises(ValidationError) as exc_info:
        HeavyCdsEtapaIn(tipo='heavy', peso=500, dist=0, radial=90)
    assert 'distância de no mínimo 1 m' in str(exc_info.value)


def test_heavy_cds_com_carga_radial_zero_aceita():
    HeavyCdsEtapaIn(tipo='heavy', peso=500, dist=150, radial=0)


# ── Data da etapa: ate hoje no dia UTC, porque a etapa e lancada em Zulu ──
# Entre 21h e 24h de Brasilia o dia Zulu ja e o seguinte: o voo que pousa
# nessa janela tem data Zulu "de amanha" no relogio local e precisa entrar.


def test_voo_da_noite_com_data_zulu_do_dia_seguinte_e_aceito():
    """02:00Z de 21/09 = 23:00 de 20/09 em Brasilia: o voo de 01:30Z de
    21/09 ja aconteceu e entra, mesmo sendo "amanha" no relogio local."""
    with freeze_time('2026-09-21 02:00:00'):
        assert validar_data_etapa(date(2026, 9, 21)) == date(2026, 9, 21)
        assert EtapaUpdate(data=date(2026, 9, 21)).data == date(2026, 9, 21)


def test_dia_seguinte_ao_dia_utc_e_recusado():
    """23:00Z de 20/09: 21/09 ainda nao chegou em Zulu."""
    with freeze_time('2026-09-20 23:00:00'):
        with pytest.raises(ValueError, match='posterior a hoje'):
            validar_data_etapa(date(2026, 9, 21))
        with pytest.raises(ValidationError, match='posterior a hoje'):
            EtapaUpdate(data=date(2026, 9, 21))
