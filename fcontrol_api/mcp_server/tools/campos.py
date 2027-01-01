"""Descrições de parâmetro usadas em mais de uma área."""

from typing import Annotated

from pydantic import Field

FUNCOES = (
    'Código da função: pil (piloto), oe (OE-3), mc (mecânico), lm '
    '(loadmaster), tf (comissário), os (observador SAR), md (médico), '
    'ml (mestre de lançamento).'
)
Ano = Annotated[int, Field(ge=2020, le=9999, description='Ano (2020+).')]
