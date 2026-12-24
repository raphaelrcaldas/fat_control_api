"""Ids de caminho limitados à faixa da chave primária."""

from http import HTTPStatus
from typing import Annotated

from fastapi import HTTPException, Path
from pydantic import AfterValidator

SMALLINT_MAX = 32_767
INTEGER_MAX = 2_147_483_647


def path_id(not_found: str, *, maximo: int):
    """Id de caminho que responde 404 quando não cabe na coluna.

    Sem isso o asyncpg estoura com 500. `Path(ge=, le=)` daria 422, e o
    front reconhece "não encontrado" pelo 404. O FastAPI resolve as
    dependências antes de validar o caminho: 401/403 seguem vindo primeiro.
    """

    def validar(valor: int) -> int:
        if not 1 <= valor <= maximo:
            raise HTTPException(
                status_code=HTTPStatus.NOT_FOUND, detail=not_found
            )
        return valor

    return Annotated[int, Path(), AfterValidator(validar)]
