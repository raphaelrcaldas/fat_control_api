from datetime import datetime, time
from typing import Annotated

from pydantic import AfterValidator, BaseModel, Field


def _sem_fuso(v: time) -> time:
    if v.tzinfo is not None:
        raise ValueError('informe a hora em Zulu, sem fuso')
    return v


HoraZulu = Annotated[time, AfterValidator(_sem_fuso)]


class RedopTotais(BaseModel):
    horas: int = Field(description='Tempo de voo, em minutos')
    voos: int = Field(description='Voos completos, de aeródromo a aeródromo')
    etapas: int = Field(description='Etapas que formam esses voos')
    pax: int = Field(description='Passageiros transportados')
    carga: int = Field(description='Carga transportada, em kg')
    comb: int = Field(description='Combustível consumido, em litros')
    lub: float = Field(description='Lubrificante consumido, em litros')
    pqd: int = Field(description='Paraquedistas lançados')
    cargas_lancadas: int = Field(description='Cargas heavy e CDS lançadas')
    peso_lancado: int = Field(description='Peso das cargas lançadas, em kg')
    comb_transf: int = Field(
        description='Combustível transferido em voo (REVO), em litros'
    )
    sem_comb: int = Field(
        description='Voos sem combustível informado em nenhuma etapa'
    )


class RedopVoo(BaseModel):
    """Voo montado com as etapas emendadas em ROTA."""

    id: int = Field(description='Id da primeira etapa do voo')
    anv: str = Field(description='Matrícula da aeronave')
    origem: str = Field(
        description='Aeródromo (ICAO), ou ROTA se falta o começo do voo'
    )
    destino: str = Field(
        description='Aeródromo (ICAO), ou ROTA se falta o fim do voo'
    )
    inicio: datetime = Field(description='Decolagem, em Zulu (UTC)')
    fim: datetime = Field(description='Pouso, em Zulu (UTC)')
    etapas: int = Field(description='Etapas que formam o voo')
    tvoo: int = Field(description='Tempo de voo, em minutos')
    comb: int | None = Field(
        description='Combustível consumido, em litros; nulo se não informado'
    )
    lub: float | None = Field(
        description='Lubrificante consumido, em litros; nulo se não informado'
    )


class RedopOut(BaseModel):
    referencia: datetime = Field(
        description='Data e hora de referência, em Zulu (UTC)'
    )
    inicio_dia: datetime = Field(
        description='24 horas antes da referência, em Zulu (UTC)'
    )
    dia: RedopTotais = Field(
        description='Voos que pousaram nas 24 horas até a referência'
    )
    acumulado: RedopTotais = Field(
        description='Voos que pousaram até a referência'
    )
    voos_dia: list[RedopVoo] = Field(
        description='Voos somados em `dia`, pela decolagem'
    )
    em_andamento: list[RedopVoo] = Field(
        description='Decolaram antes da referência e pousaram depois: fora'
    )
    incompletos: list[RedopVoo] = Field(
        description=(
            'Iniciados antes da referência e sem um dos trechos na '
            'operação: fora'
        )
    )
