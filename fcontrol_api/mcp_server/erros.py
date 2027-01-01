"""Erro de argumento de tool, em português e sem a moldura do Pydantic.

Vale para todas as áreas. Os demais erros não passam por aqui: o que não é
`ToolError` continua mascarado.
"""

from fastmcp.exceptions import ToolError, ValidationError
from fastmcp.server.middleware import Middleware
from pydantic import ValidationError as ErroDoPydantic

ERROS_POR_RESPOSTA = 30
_INTEIRO = 'deve ser um número inteiro'
_NUMERO = 'deve ser um número'
_LOGICO = 'deve ser verdadeiro ou falso'
_DATA = 'data inválida; use AAAA-MM-DD'
_HORA = 'horário inválido; use HH:MM'
_OBJETO = 'deve ser um objeto com os campos descritos na tool'

# Tipo de erro do Pydantic -> texto; `{...}` vem do contexto do erro
_TEXTOS = {
    'missing': 'campo obrigatório',
    'missing_argument': 'parâmetro obrigatório',
    'unexpected_keyword_argument': 'parâmetro desconhecido',
    'extra_forbidden': 'campo desconhecido',
    'int_type': _INTEIRO,
    'int_parsing': _INTEIRO,
    'int_from_float': _INTEIRO,
    'float_type': _NUMERO,
    'float_parsing': _NUMERO,
    'finite_number': _NUMERO,
    'bool_type': _LOGICO,
    'bool_parsing': _LOGICO,
    'string_type': 'deve ser um texto',
    'string_too_short': 'deve ter no mínimo {min_length} caracteres',
    'string_too_long': 'deve ter no máximo {max_length} caracteres',
    'string_pattern_mismatch': 'formato inválido',
    'list_type': 'deve ser uma lista',
    'too_short': 'deve ter no mínimo {min_length} itens',
    'too_long': 'deve ter no máximo {max_length} itens',
    'greater_than': 'deve ser maior que {gt}',
    'greater_than_equal': 'deve ser no mínimo {ge}',
    'less_than': 'deve ser menor que {lt}',
    'less_than_equal': 'deve ser no máximo {le}',
    'literal_error': 'valor não aceito; use {expected}',
    'date_type': _DATA,
    'date_parsing': _DATA,
    'date_from_datetime_parsing': _DATA,
    'date_from_datetime_inexact': _DATA,
    'time_type': _HORA,
    'time_parsing': _HORA,
    'uuid_type': 'identificador inválido',
    'uuid_parsing': 'identificador inválido',
    'dict_type': _OBJETO,
    'model_type': _OBJETO,
    'model_attributes_type': _OBJETO,
    'dataclass_type': _OBJETO,
}


def _onde(loc: tuple[int | str, ...]) -> str:
    """('etapas', 1, 'tripulantes', 0, 'trip_id') -> texto contado de 1.

    O item de uma lista de primeiro nível vira `Etapa 2`.
    """
    partes: list[str] = []
    resto = list(loc)
    if len(resto) > 1 and isinstance(resto[1], int):
        nome, posicao, *resto = resto
        partes.append(
            f'{str(nome).removesuffix("s").capitalize()} {posicao + 1}'
        )
    for parte in resto:
        if isinstance(parte, int):
            partes[-1] += f' (item {parte + 1})'
        else:
            partes.append(parte)

    return ', '.join(partes)


def _motivo(erro: dict) -> str:
    contexto = erro.get('ctx', {})
    # Mensagem dos validadores do projeto, inteira
    if erro['type'] in {'value_error', 'assertion_error'}:
        return str(contexto['error'])

    if 'expected' in contexto:
        contexto = {
            **contexto,
            'expected': contexto['expected'].replace(' or ', ' ou '),
        }

    texto = _TEXTOS.get(erro['type'], 'valor inválido').format(**contexto)
    if 1 in {contexto.get('min_length'), contexto.get('max_length')}:
        texto = texto.replace(' itens', ' item')
        texto = texto.replace(' caracteres', ' caractere')

    return texto


def mensagem(erro: ErroDoPydantic) -> str:
    erros = erro.errors(include_url=False, include_input=False)
    linhas = [
        f'- {": ".join(filter(None, (_onde(e["loc"]), _motivo(e))))}'
        for e in erros[:ERROS_POR_RESPOSTA]
    ]
    if len(erros) > ERROS_POR_RESPOSTA:
        linhas.append(f'- e mais {len(erros) - ERROS_POR_RESPOSTA} erros')

    return '\n'.join(['Dados inválidos:', *linhas])


class ErrosDeArgumento(Middleware):
    async def on_call_tool(self, context, call_next):
        try:
            return await call_next(context)
        except ValidationError as erro:
            if not isinstance(erro.__cause__, ErroDoPydantic):
                raise
            raise ToolError(mensagem(erro.__cause__)) from erro
