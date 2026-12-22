"""Apuracao individual por funcao exercida, sem funcao principal."""

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date

from sqlalchemy import Row

from fcontrol_api.schemas.estatistica.relatorio_anual import (
    AeronaveFuncaoAnual,
    FuncaoAnual,
    MetricasAnuais,
    ProjetoAnual,
    ResumoAnual,
)
from fcontrol_api.services.horas_voo import SaldoAno


@dataclass(frozen=True)
class EtapaApurada:
    id: int
    data: date
    tvoo: int
    pousos: int
    is_simulador: bool
    func: str
    nome: str
    modelo: str
    diurno: int
    noturno: int
    nvg: int


def _somar(total: MetricasAnuais, etapa: EtapaApurada) -> None:
    total.tvoo += etapa.tvoo
    total.diurno += etapa.diurno
    total.noturno += etapa.noturno
    total.nvg += etapa.nvg
    total.sem_regime += max(
        etapa.tvoo - etapa.diurno - etapa.noturno - etapa.nvg, 0
    )
    total.pousos += etapa.pousos
    total.etapas += 1
    if total.ultimo_voo is None or etapa.data > total.ultimo_voo:
        total.ultimo_voo = etapa.data


def apurar_resumo(etapas: list[EtapaApurada]) -> ResumoAnual:
    """Uma etapa conta uma vez no total e uma vez em cada funcao exercida.

    Novos lancamentos impedem tripulante repetido na etapa. A deduplicacao
    permanece defensiva para dados historicos, sem reescrever esses vinculos.
    """
    total = MetricasAnuais()
    por_funcao: dict[str, FuncaoAnual] = {}
    por_modelo: dict[tuple[str, str], AeronaveFuncaoAnual] = {}
    vistas: set[int] = set()
    funcoes_vistas: set[tuple[int, str]] = set()

    for etapa in etapas:
        if etapa.id not in vistas:
            _somar(total, etapa)
            vistas.add(etapa.id)
        func_key = (etapa.id, etapa.func)
        if func_key in funcoes_vistas:
            continue
        funcoes_vistas.add(func_key)

        if etapa.func not in por_funcao:
            por_funcao[etapa.func] = FuncaoAnual(
                func=etapa.func,
                nome=etapa.nome,
            )
        _somar(por_funcao[etapa.func], etapa)

        modelo_key = (etapa.modelo, etapa.func)
        if modelo_key not in por_modelo:
            por_modelo[modelo_key] = AeronaveFuncaoAnual(
                modelo=etapa.modelo,
                func=etapa.func,
                nome=etapa.nome,
            )
        _somar(por_modelo[modelo_key], etapa)

    return ResumoAnual(
        total=total,
        por_funcao=sorted(por_funcao.values(), key=lambda r: r.func),
        por_aeronave_funcao=sorted(
            por_modelo.values(),
            key=lambda r: (r.modelo, r.func),
        ),
    )


def somar_saldo(total: MetricasAnuais | ProjetoAnual, saldo: SaldoAno) -> None:
    """Horas no ano do cadastro: sem regime, sem pouso e sem etapa."""
    total.tvoo += saldo.min_ano
    total.sem_regime += saldo.min_ano
    if saldo.ultimo_voo is not None and (
        total.ultimo_voo is None or saldo.ultimo_voo > total.ultimo_voo
    ):
        total.ultimo_voo = saldo.ultimo_voo


def apurar_por_projeto(
    etapas: Iterable[Row], saldos: Iterable[SaldoAno]
) -> list[ProjetoAnual]:
    """Uma linha por projeto com etapa ou com horas no ano do cadastro.

    `etapas` são as linhas de `etapas_da_pessoa` (uma por etapa e função):
    cada etapa conta uma vez. O projeto é o da aeronave (`proj_is_sim`),
    não `Missao.is_simulador`, que separa os quadros.
    """
    projetos: dict[str, ProjetoAnual] = {}
    vistas: set[int] = set()
    for etapa in etapas:
        if etapa.id in vistas:
            continue
        vistas.add(etapa.id)
        linha = projetos.setdefault(
            etapa.projeto,
            ProjetoAnual(
                projeto=etapa.projeto,
                modelo=etapa.modelo,
                is_sim=etapa.proj_is_sim,
            ),
        )
        linha.tvoo += etapa.tvoo
        linha.diurno += etapa.diurno
        linha.noturno += etapa.noturno
        linha.nvg += etapa.nvg
        linha.sem_regime += max(
            etapa.tvoo - etapa.diurno - etapa.noturno - etapa.nvg, 0
        )
        if linha.ultimo_voo is None or etapa.data > linha.ultimo_voo:
            linha.ultimo_voo = etapa.data
    for saldo in saldos:
        linha = projetos.setdefault(
            saldo.projeto,
            ProjetoAnual(
                projeto=saldo.projeto,
                modelo=saldo.modelo,
                is_sim=saldo.is_sim,
            ),
        )
        somar_saldo(linha, saldo)
        linha.horas_cadastro += saldo.min_ano
    return sorted(
        projetos.values(), key=lambda p: (p.is_sim, p.modelo.casefold())
    )
