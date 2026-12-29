"""Schemas Pydantic para Ordem de Missão (OM)"""

import re
from datetime import date, datetime
from typing import Annotated, Literal

from fastapi import Body
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    RootModel,
    field_validator,
    model_validator,
)

from fcontrol_api.enums.posto_grad import PostoGradEnum
from fcontrol_api.schemas.etiquetas import EtiquetaSchema
from fcontrol_api.schemas.ops.tripulantes import TripBasicInfo

# Constantes de validação
TVOO_MINIMO = 5  # Tempo mínimo de voo em minutos
ICAO_CODE_LENGTH = 4  # Código ICAO de aeródromo

# Mesmo conjunto usado por normalizeEtapaEsforcoAereo no client.
ESFORCO_AEREO_WHITESPACE = re.compile(
    r'[\u0009-\u000d\u001c-\u0020\u0085\u00a0\u1680'
    r'\u2000-\u200a\u2028\u2029\u202f\u205f\u3000\ufeff]+'
)

# Status válidos de uma OM (whitelist aplicada na entrada de updates)
StatusOrdem = Literal['rascunho', 'aprovada', 'cancelada']


# --- Campo Especial (usado como JSONB) ---
class CampoEspecial(BaseModel):
    """Item das ordens especiais da OM."""

    label: Annotated[str, Field(description='Título do item')]
    valor: Annotated[str, Field(description='Texto do item')]


# --- Etapa ---
class EtapaBase(BaseModel):
    dt_dep: Annotated[
        datetime,
        Body(
            description=(
                'Decolagem, em Zulu (UTC), ISO 8601. Minutos múltiplos de 5'
            )
        ),
    ]
    origem: Annotated[
        str, Field(description='Código ICAO do aeródromo de decolagem')
    ]
    dest: Annotated[str, Field(description='Código ICAO do destino')]
    dt_arr: Annotated[
        datetime,
        Body(
            description=(
                'Pouso, em Zulu (UTC), ISO 8601. Minutos múltiplos de 5; '
                'ao menos 5 minutos após a decolagem'
            )
        ),
    ]
    alternativa: Annotated[
        str, Field(description='Código ICAO do aeródromo de alternativa')
    ]
    tvoo_alt: Annotated[
        int,
        Field(
            description=(
                'Tempo de voo estimado até a alternativa, em minutos '
                '(mínimo 5)'
            )
        ),
    ]
    qtd_comb: Annotated[
        int, Field(description='Combustível da etapa, em toneladas')
    ]
    esf_aer: Annotated[
        str,
        Field(
            description=(
                'Esforço aéreo alocado à etapa, em texto livre (não são '
                'minutos, ao contrário do `esf_aer` da ordem)'
            )
        ),
    ]

    @field_validator('esf_aer', mode='before')
    @classmethod
    def normalizar_espacos_esforco_aereo(cls, v: object) -> object:
        if isinstance(v, str):
            return ESFORCO_AEREO_WHITESPACE.sub(' ', v).strip()
        return v

    @field_validator('dt_dep', 'dt_arr')
    @classmethod
    def minutos_multiplos_de_5(cls, v: datetime) -> datetime:
        if v.minute % 5 != 0:
            raise ValueError(
                f'Os minutos devem ser múltiplos de 5 (recebido: {v.minute})'
            )
        return v

    @field_validator('tvoo_alt')
    @classmethod
    def tvoo_minimo_5_minutos(cls, v: int) -> int:
        if v < TVOO_MINIMO:
            raise ValueError(f'Tempo de voo mínimo é {TVOO_MINIMO} minutos')
        return v

    @model_validator(mode='after')
    def dt_arr_maior_que_dt_dep(self) -> 'EtapaBase':
        if self.dt_arr <= self.dt_dep:
            raise ValueError(
                'Data/hora de chegada deve ser posterior à decolagem'
            )
        # Valida tvoo_etp calculado (dt_arr - dt_dep) >= TVOO_MINIMO
        tvoo_etp = int((self.dt_arr - self.dt_dep).total_seconds() / 60)
        if tvoo_etp < TVOO_MINIMO:
            raise ValueError(
                f'Tempo de voo da etapa deve ser no mínimo {TVOO_MINIMO} min '
                f'(calculado: {tvoo_etp})'
            )
        return self


class EtapaCreate(EtapaBase):
    esf_aer: Annotated[
        str,
        Field(
            min_length=1,
            description=(
                'Esforço aéreo alocado à etapa, em texto livre (não são '
                'minutos, ao contrário do `esf_aer` da ordem). Espaços '
                'repetidos são reduzidos a um'
            ),
        ),
    ]


class EtapaOut(EtapaBase):
    id: int
    ordem_id: int
    tvoo_etp: Annotated[
        int,
        Field(description='Tempo de voo da etapa (pouso - decolagem), em min'),
    ]
    model_config = ConfigDict(from_attributes=True)


class EtapaListItem(BaseModel):
    """Schema simplificado de etapa para listagem de ordens"""

    dt_dep: Annotated[datetime, Body()]
    origem: str
    dest: str
    model_config = ConfigDict(from_attributes=True)


# --- Tripulação ---
class TripulacaoOrdemCreate(BaseModel):
    tripulante_id: int
    funcao: str  # pil, mc, lm, tf, oe, os


class TripulacaoOrdemOut(BaseModel):
    id: int
    tripulante_id: Annotated[
        int, Field(description='Id do tripulante (não é o id do usuário)')
    ]
    funcao: Annotated[
        str,
        Field(
            description=(
                'Código da função na OM, do catálogo da unidade '
                '(`GET /config/funcoes`); ex.: `pil` piloto, `mc` mecânico, '
                '`lm` loadmaster'
            )
        ),
    ]
    p_g: Annotated[
        PostoGradEnum,
        Field(
            description=(
                'Posto/graduação gravado quando o militar entrou na OM nesta '
                'função; promoção posterior não altera'
            )
        ),
    ]
    tripulante: TripBasicInfo | None = None
    model_config = ConfigDict(from_attributes=True)


# --- Tripulação agrupada por função (formato do frontend) ---
# A lista de funções é **dado, não código**: o catálogo é por unidade
# (`funcoes_uae`), então este schema aceita qualquer chave e quem valida
# é o serviço, contra o que a org ativa opera. Um conjunto fixo de
# chaves aqui descartava em silêncio as funções de fora dele (`md`,
# `ml`) — e, como o update apaga e recria a tripulação, uma edição que
# só trocava a data apagava esses tripulantes da ordem.
class TripulacaoAgrupada(RootModel[dict[str, list[int]]]):
    """Mapa de código de função para ids de tripulante.

    As chaves são as funções que a unidade opera (`GET /config/funcoes`);
    ex.: `pil` piloto, `mc` mecânico, `lm` loadmaster. Os tripulantes têm
    de ser da organização ativa.
    """

    root: dict[str, list[int]] = {}


# --- Ordem de Missão ---
# Core: campos essenciais compartilhados entre todos os schemas
class OrdemMissaoCore(BaseModel):
    """Campos essenciais de uma Ordem de Missão"""

    matricula_anv: Annotated[
        str, Field(description='Matrícula de uma aeronave cadastrada')
    ]
    tipo: Annotated[
        str, Field(max_length=100, description='Descrição da missão')
    ]
    projeto: Annotated[
        str, Field(description='Projeto da aeronave, ex.: `KC-390`')
    ]
    status: Annotated[
        str,
        Field(
            description=(
                '`rascunho`, `aprovada` ou `cancelada`. Na criação o valor '
                'enviado é ignorado: a ordem nasce `rascunho`'
            )
        ),
    ]
    doc_ref: Annotated[
        str | None,
        Field(
            max_length=100, default=None, description='Documento de referência'
        ),
    ] = None
    data_saida: Annotated[
        date | None,
        Field(
            description=(
                'Dia (UTC) da primeira decolagem, derivado das etapas pelo '
                'servidor; na criação o valor enviado é ignorado'
            )
        ),
    ] = None
    esf_aer: Annotated[
        int,
        Field(
            description=(
                'Esforço aéreo total da ordem, em minutos; não pode ser menor '
                'que a soma do tempo de voo das etapas'
            )
        ),
    ] = 0


# --- INPUT: Schemas de entrada (frontend → backend) ---
class OrdemMissaoCreate(OrdemMissaoCore):
    """Criação de OM - numero será gerado pelo backend"""

    campos_especiais: Annotated[
        list[CampoEspecial], Field(description='Ordens especiais')
    ] = []
    etapas: list[EtapaCreate] = []
    tripulacao: TripulacaoAgrupada | None = None
    etiquetas_ids: Annotated[
        list[int],
        Field(
            description=(
                'Ids de etiquetas da organização ativa; os demais são '
                'ignorados'
            )
        ),
    ] = []


class OrdemMissaoUpdate(BaseModel):
    """Atualização parcial de OM - todos campos opcionais.

    Chave ausente mantém o valor gravado. Nos campos simples, `null` também
    mantém; nas listas e na tripulação, `null` esvazia.
    """

    numero: Annotated[
        str | None,
        Field(
            description=(
                'Número da OM. Só pode ser alterado se a ordem resultar '
                '`aprovada`, e é único por unidade e ano. Na aprovação é '
                'gerado pelo servidor. Em ordem já aprovada, vazio ou `auto` '
                'são recusados; `null` mantém o gravado'
            )
        ),
    ] = None
    matricula_anv: Annotated[
        str | None,
        Field(description='Matrícula de uma aeronave cadastrada'),
    ] = None
    tipo: Annotated[
        str | None,
        Field(max_length=100, description='Descrição da missão'),
    ] = None
    projeto: Annotated[
        str | None, Field(description='Projeto da aeronave, ex.: `KC-390`')
    ] = None
    status: Annotated[
        StatusOrdem | None,
        Field(
            description=(
                'Transições permitidas: `rascunho` para `aprovada` e '
                '`aprovada` para `cancelada`. Com `cancelada`, os demais '
                'campos são ignorados'
            )
        ),
    ] = None
    doc_ref: Annotated[
        str | None,
        Field(
            max_length=100,
            description='Documento de referência. Para limpar, envie `""`',
        ),
    ] = None
    data_saida: Annotated[
        date | None,
        Field(
            description=(
                'Dia (UTC) da primeira decolagem. O servidor o deriva das '
                'etapas: não envie'
            )
        ),
    ] = None
    esf_aer: Annotated[
        int | None,
        Field(
            description=(
                'Esforço aéreo total da ordem, em minutos; não pode ser menor '
                'que a soma do tempo de voo das etapas'
            )
        ),
    ] = None
    campos_especiais: Annotated[
        list[CampoEspecial] | None,
        Field(description='Ordens especiais; substitui a lista inteira'),
    ] = None
    etapas: Annotated[
        list[EtapaCreate] | None,
        Field(description='Substitui todas as etapas; `null` ou `[]` remove'),
    ] = None
    tripulacao: Annotated[
        TripulacaoAgrupada | None,
        Field(
            description=(
                'Substitui a tripulação inteira (função omitida do mapa fica '
                'vazia); `null` remove todos'
            )
        ),
    ] = None
    etiquetas_ids: Annotated[
        list[int] | None,
        Field(
            description=(
                'Substitui as etiquetas; `null` ou `[]` remove. Ids de outra '
                'organização são ignorados'
            )
        ),
    ] = None


# --- OUTPUT: Schemas de saída (backend → frontend) ---
class OrdemMissaoOut(OrdemMissaoCore):
    """Resposta completa de uma OM"""

    id: int
    numero: Annotated[
        str,
        Field(
            description=(
                'Número sequencial por unidade e ano, gerado na aprovação; '
                '`auto` enquanto não houver'
            )
        ),
    ]
    campos_especiais: Annotated[
        list[CampoEspecial], Field(description='Ordens especiais')
    ] = []
    etapas: list[EtapaOut] = []
    tripulacao: list[TripulacaoOrdemOut] = []
    etiquetas: list[EtiquetaSchema] = []

    created_by: Annotated[int, Field(description='Id do usuário criador')]
    created_at: Annotated[datetime, Body()]
    updated_at: Annotated[datetime | None, Body()] = None
    deleted_at: Annotated[datetime | None, Body()] = None

    model_config = ConfigDict(from_attributes=True)


class OrdemMissaoList(OrdemMissaoCore):
    """Resposta simplificada para listagem de OMs"""

    id: int
    numero: str
    esf_aer: int
    etapas: list[EtapaListItem] = []
    etiquetas: list[EtiquetaSchema] = []

    created_at: Annotated[datetime, Body()]
    updated_at: Annotated[datetime | None, Body()] = None

    model_config = ConfigDict(from_attributes=True)


# --- Sugestão de Rota ---
class RouteSuggestionOut(BaseModel):
    """Sugestão de rota combinando dados de rota completa e destino.

    Realiza duas buscas:
    1. Rota completa (origem + dest): tvoo_etp, qtd_comb
    2. Apenas destino: alternativa, tvoo_alt

    Permite sugerir alternativa mesmo para rotas nunca voadas,
    desde que o destino já tenha sido visitado anteriormente.
    """

    dest: str
    # Dados do destino (preenchidos se destino existir em alguma etapa)
    alternativa: str | None = None
    tvoo_alt: int | None = None

    # Dados da rota completa (preenchidos se rota origem+dest existir)
    origem: str | None = None
    tvoo_etp: int | None = None  # tempo de voo em minutos
    qtd_comb: int | None = None

    # Flags de proveniência
    has_route_data: bool = False  # True se encontrou rota completa
    has_destination_data: bool = False  # True se encontrou dados do destino

    model_config = ConfigDict(from_attributes=True)
