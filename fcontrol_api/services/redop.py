"""Voos de uma operação para o REDOP (Relatório Diário Operacional).

`ROTA` no lugar do aeródromo marca um corte em voo (00:00Z, troca de tipo de
missão): os trechos emendados são um voo só.
"""

from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from fcontrol_api.models.estatistica.etapa import Etapa

EM_ROTA = 'ROTA'


def _inicio(etapa: Etapa) -> datetime:
    return datetime.combine(etapa.data, etapa.dep)


def _fim(etapa: Etapa) -> datetime:
    return _inicio(etapa) + timedelta(minutes=etapa.tvoo)


@dataclass
class Voo:
    """Etapas emendadas, da primeira decolagem ao último pouso (Zulu)."""

    etapas: list[Etapa] = field(default_factory=list)

    @property
    def inicio(self) -> datetime:
        return _inicio(self.etapas[0])

    @property
    def fim(self) -> datetime:
        return _fim(self.etapas[-1])

    @property
    def completo(self) -> bool:
        """De aeródromo a aeródromo."""
        return (
            self.etapas[0].origem != EM_ROTA
            and self.etapas[-1].destino != EM_ROTA
        )

    def soma(self, campo: str):
        """Soma dos trechos; `None` se nenhum deles tem o dado."""
        valores = [
            v for e in self.etapas if (v := getattr(e, campo)) is not None
        ]
        return sum(valores) if valores else None


def montar_voos(etapas: Iterable[Etapa]) -> list[Voo]:
    """Emenda os trechos em ROTA da mesma missão e aeronave, quando um começa
    na hora em que o outro termina. Trecho sem par vira voo incompleto."""
    voos: list[Voo] = []
    abertos: dict[tuple, list[Voo]] = {}
    for etapa in sorted(etapas, key=lambda e: (_inicio(e), e.id)):
        grupo = (etapa.missao_id, etapa.anv)
        espera = (
            abertos.get((*grupo, _inicio(etapa)))
            if etapa.origem == EM_ROTA
            else None
        )
        if espera:
            voo = espera.pop(0)
        else:
            voo = Voo()
            voos.append(voo)
        voo.etapas.append(etapa)
        if etapa.destino == EM_ROTA:
            abertos.setdefault((*grupo, _fim(etapa)), []).append(voo)
    return voos
