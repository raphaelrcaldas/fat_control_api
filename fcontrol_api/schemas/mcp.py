import re
from datetime import datetime, time, timedelta
from typing import Annotated, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
    model_validator,
)

from fcontrol_api.schemas.estatistica.etapa import (
    EtapaCreateNested,
    HeavyCdsEtapaIn,
    OIEtapaIn,
    PqdEtapaIn,
    RevoEtapaIn,
    TripEtapaIn,
)

# Listas da etapa e o schema de cada item, para recusar campo desconhecido
# sem mudar os schemas que a tela usa
_ITENS_DA_ETAPA = {
    'tripulantes': TripEtapaIn,
    'oi_etapas': OIEtapaIn,
    'pqd': PqdEtapaIn,
    'revo': RevoEtapaIn,
    'heavy_cds': HeavyCdsEtapaIn,
}
# Números da etapa e dos itens: texto e booleano não são convertidos
_CAMPOS_NUMERICOS = frozenset({
    'tvoo',
    'pousos',
    'tow',
    'pax',
    'carga',
    'comb',
    'lub',
    'trip_id',
    'esf_aer_id',
    'tipo_missao_id',
    'qtd',
    'comb_transf',
    'peso',
    'dist',
    'radial',
})


def _so_numeros(dados: dict, onde: str) -> None:
    for campo, valor in dados.items():
        if campo in _CAMPOS_NUMERICOS and isinstance(valor, (str, bool)):
            msg = (
                f'{onde}{campo}: informe um número, sem aspas e sem '
                'verdadeiro/falso'
            )
            raise ValueError(msg)


class McpTokenCreate(BaseModel):
    nome: Annotated[
        str,
        StringConstraints(
            strip_whitespace=True,
            min_length=1,
            max_length=80,
            # Sem caracteres de controle: o NUL derruba o INSERT com 500.
            pattern=r'^[^\x00-\x1f\x7f-\x9f]*$',
        ),
    ] = Field(
        description='Rótulo para reconhecer onde o token é usado',
    )
    dias: Literal[30, 90] = Field(
        default=90, description='Validade em dias, a contar da criação'
    )
    pode_cadastrar: bool = Field(
        default=True,
        description='true: consulta e cadastra; false: somente consulta',
    )
    senha: str = Field(
        max_length=128,
        repr=False,
        description='Senha atual do usuário, para confirmar a criação',
    )


class McpTokenOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    nome: str
    uae: str = Field(description='Sigla da organização em que o token age')
    pode_cadastrar: bool = Field(
        description='true: consulta e cadastra; false: somente consulta'
    )
    created_at: datetime
    expires_at: datetime = Field(description='Fim da validade, em UTC')
    revoked_at: datetime | None = Field(
        default=None, description='Quando foi revogado, em UTC'
    )
    last_used_at: datetime | None = Field(
        default=None, description='Último uso aceito, em UTC'
    )


class McpTokenCreated(McpTokenOut):
    token: str = Field(
        repr=False,
        description='Valor do token. Só é devolvido nesta resposta',
    )


class EtapaFicha(EtapaCreateNested):
    """Etapa lida da ficha, como entra em `validar_etapas`."""

    # Campo com nome errado seria descartado em silêncio
    model_config = ConfigDict(extra='forbid')

    sagem: bool = False
    parte1: bool = False
    obs: str | None = None

    @model_validator(mode='before')
    @classmethod
    def conferir_entrada(cls, dados):
        """Antes da conversão de tipos, na etapa e nos itens das listas."""
        if not isinstance(dados, dict):
            return dados
        _so_numeros(dados, '')
        for lista, schema in _ITENS_DA_ETAPA.items():
            itens = dados.get(lista)
            if not isinstance(itens, list):
                continue
            for i, item in enumerate(itens):
                if not isinstance(item, dict):
                    continue
                onde = f'{lista} (item {i + 1}), '
                extras = sorted(set(item) - set(schema.model_fields))
                if extras:
                    nomes = ', '.join(extras)
                    raise ValueError(f'{onde}campo desconhecido: {nomes}')
                _so_numeros(item, onde)
        return dados

    @field_validator('tripulantes')
    @classmethod
    def codigos_do_catalogo(cls, v: list[TripEtapaIn]) -> list[TripEtapaIn]:
        # Antes da checagem de posição de piloto repetida, que diferencia
        # maiúsculas
        return [
            t.model_copy(
                update={
                    'func': t.func.lower(),
                    'func_bordo': t.func_bordo.upper(),
                }
            )
            for t in v
        ]

    @field_validator('origem', 'destino', 'anv')
    @classmethod
    def maiusculas(cls, v: str) -> str:
        # A gravação já converte; a checagem de colisão precisa do mesmo valor
        return v.upper()

    @field_validator('origem', 'destino')
    @classmethod
    def codigo_de_local(cls, v: str) -> str:
        if not re.fullmatch(r'[A-Z0-9]{4}', v):
            msg = 'Use 4 letras ou números, sem espaço (ICAO ou ROTA)'
            raise ValueError(msg)
        return v

    @field_validator('lub')
    @classmethod
    def uma_casa_decimal(cls, v: float | None) -> float | None:
        # A coluna é Numeric(5,1): o banco arredondaria em silêncio
        if v is not None and round(v, 1) != v:
            raise ValueError('Informe no máximo uma casa decimal')
        return v

    @field_validator('dep', 'arr')
    @classmethod
    def horario_zulu(cls, v: time) -> time:
        # A coluna não tem fuso: um offset seria descartado em silêncio
        if v.utcoffset() not in {None, timedelta()}:
            raise ValueError('Os horários são Zulu (UTC): informe sem fuso')
        if v.second or v.microsecond:
            raise ValueError('Informe o horário em HH:MM, sem segundos')
        return v.replace(tzinfo=None)
