from typing import Annotated

from pydantic import BaseModel, Field

Minutos = Annotated[int, Field(description='Tempo de voo em minutos')]
Meses = Annotated[
    list['AnvMesData'],
    Field(description='Sempre 12 itens, de janeiro a dezembro'),
]


class AnvMesData(BaseModel):
    """Horas voadas e pousos de um mes."""

    tvoo: Minutos
    pousos: int


class AnvHorasRow(BaseModel):
    """Uma aeronave com dados mensais."""

    matricula: str
    meses: Meses
    total_tvoo: Minutos
    total_pousos: int


class AnvHorasResponse(BaseModel):
    """Resposta completa com todas ANVs e totais."""

    items: Annotated[
        list[AnvHorasRow], Field(description='Aeronaves, por matrícula')
    ]
    total_meses: Meses
    total_tvoo: Minutos
    total_pousos: int
