"""Guarda de combinacao invalida de `consultar_etapas`."""

from datetime import date

import pytest

from fcontrol_api.services.relatorio_tripulante import consultar_etapas


def test_detalhes_sem_vinculos_levanta_erro():
    """Detalhes sem vinculos geraria produto cartesiano."""
    with pytest.raises(ValueError, match='detalhes exige vinculos'):
        consultar_etapas(
            1, '11gt', date(2025, 3, 31), vinculos=False, detalhes=True
        )


@pytest.mark.parametrize(
    ('vinculos', 'detalhes'), [(True, False), (True, True), (False, False)]
)
def test_demais_combinacoes_montam_a_consulta(vinculos, detalhes):
    consulta = consultar_etapas(
        1, '11gt', date(2025, 3, 31), vinculos=vinculos, detalhes=detalhes
    )
    assert consulta is not None
