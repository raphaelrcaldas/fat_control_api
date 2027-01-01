"""Texto dos erros de argumento (`mcp_server/erros.py`)."""

from typing import Annotated

import pytest
from pydantic import BaseModel, Field, ValidationError

from fcontrol_api.mcp_server.erros import mensagem


@pytest.mark.parametrize(
    ('tipo', 'limites', 'valor', 'trecho'),
    [
        (list[int], {'min_length': 1}, [], 'deve ter no mínimo 1 item'),
        (list[int], {'max_length': 1}, [1, 2], 'deve ter no máximo 1 item'),
        (list[int], {'min_length': 2}, [], 'deve ter no mínimo 2 itens'),
        (str, {'min_length': 1}, '', 'deve ter no mínimo 1 caractere'),
        (str, {'max_length': 1}, 'ab', 'deve ter no máximo 1 caractere'),
        (str, {'max_length': 2}, 'abc', 'deve ter no máximo 2 caracteres'),
    ],
)
def test_singular_e_plural(tipo, limites, valor, trecho):
    class Modelo(BaseModel):
        campo: Annotated[tipo, Field(**limites)]

    with pytest.raises(ValidationError) as erro:
        Modelo(campo=valor)

    assert mensagem(erro.value).splitlines()[1] == f'- campo: {trecho}'
