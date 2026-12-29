from datetime import date, datetime
from decimal import Decimal
from typing import Annotated, Literal, Optional

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    field_serializer,
    model_validator,
)

from fcontrol_api.schemas.cegep.missoes import FragMisEmbed, FragMisSchema
from fcontrol_api.schemas.users import UserPublic
from fcontrol_api.utils.sanitize import TextoLivre

ComissOrderBy = Literal[
    'militar',
    'data_ab',
    'data_fc',
    'tipo',
    'completude',
    'modulo',
    'previsto',
    'computado',
    'restante',
]

#: Quantidade de ajuda de custo: lista fechada do domínio, comum à escrita
#: do comissionamento e às propostas (zero reprova).
QtdAjuda = Literal[0.5, 1, 1.5, 2]

# O mínimo vale sobre o texto já limpo pelo `TextoLivre`.
DocObrigatorio = Annotated[TextoLivre, Field(min_length=1)]


class ComissReadSchema(BaseModel):
    id: Optional[int] = None
    user_id: int
    status: Literal['aberto', 'fechado']
    dep: bool = False

    data_ab: date
    qtd_aj_ab: float
    valor_aj_ab: float

    data_fc: date
    qtd_aj_fc: float
    valor_aj_fc: float

    dias_cumprir: int | None = None

    doc_prop: TextoLivre
    doc_aut: TextoLivre
    doc_enc: TextoLivre | None = None

    model_config = ConfigDict(from_attributes=True)


class ComissAberto(BaseModel):
    """Comissionamento aberto de um militar, visto da organização ativa."""

    id: int | None = Field(
        description='Nulo quando o comissionamento é de outra organização'
    )
    data_ab: date | None = Field(
        description=(
            'Data de abertura (AAAA-MM-DD); nula quando o comissionamento é '
            'de outra organização'
        )
    )


class ComissSchema(ComissReadSchema):
    """Contrato de escrita; registros legados usam ComissReadSchema."""

    id: Optional[int] = Field(
        default=None,
        description=(
            'Ignorado na criação; na atualização, se enviado, deve ser o '
            'mesmo da URL'
        ),
    )
    user_id: int = Field(description='Militar titular; não muda depois')
    status: Literal['aberto', 'fechado'] = Field(
        description=(
            '`aberto`: em andamento (um por militar); `fechado`: encerrado, '
            'com o financeiro congelado'
        )
    )
    dep: bool = Field(default=False, description='Militar com dependente')

    data_ab: date = Field(description='Data de abertura (AAAA-MM-DD)')
    qtd_aj_ab: QtdAjuda = Field(
        description='Quantidade de ajudas de custo na abertura'
    )
    valor_aj_ab: Decimal = Field(
        ge=0,
        max_digits=14,
        decimal_places=2,
        description='Valor da ajuda de custo na abertura, em reais',
    )
    data_fc: date = Field(
        description='Data de fechamento (AAAA-MM-DD), não anterior à abertura'
    )
    qtd_aj_fc: QtdAjuda = Field(
        description='Quantidade de ajudas de custo no fechamento'
    )
    valor_aj_fc: Decimal = Field(
        ge=0,
        max_digits=14,
        decimal_places=2,
        description='Valor da ajuda de custo no fechamento, em reais',
    )
    dias_cumprir: int | None = Field(
        default=None,
        ge=0,
        description=(
            'Dias a cumprir; nulo ou 0 = comissionamento medido por valor'
        ),
    )

    doc_prop: DocObrigatorio = Field(description='Documento da proposta')
    doc_aut: DocObrigatorio = Field(description='Documento da autorização')
    doc_enc: TextoLivre | None = Field(
        default=None, description='Documento de encerramento'
    )

    @model_validator(mode='after')
    def validar_periodo(self):
        if self.data_fc < self.data_ab:
            raise ValueError('Fechamento anterior à abertura')
        return self

    @field_serializer('valor_aj_ab', 'valor_aj_fc', when_used='json')
    def serialize_money(self, value: Decimal) -> float:
        return float(value)


class ComissLogOut(BaseModel):
    id: int
    user: UserPublic
    action: str
    before: dict | None
    after: dict | None
    timestamp: datetime

    model_config = ConfigDict(from_attributes=True)


class ComissPublic(BaseModel):
    """Comissionamento com dados de usuário e valores do cache."""

    id: int
    status: str
    dep: bool = False
    data_ab: date
    qtd_aj_ab: float
    valor_aj_ab: float
    data_fc: date
    qtd_aj_fc: float
    valor_aj_fc: float
    dias_cumprir: int | None = None
    doc_prop: str
    doc_aut: str
    doc_enc: str | None = None
    user: UserPublic
    dias_comp: float = 0
    diarias_comp: float = 0
    vals_comp: float = 0
    modulo: bool = False
    completude: float = 0
    missoes_count: int = 0
    # True quando algum custo de missão agregado está desatualizado, de
    # modo que os totais podem estar subestimados (ver recalcular_cache).
    cache_inconsistente: bool = False

    model_config = ConfigDict(from_attributes=True)


class ComissDetail(ComissPublic):
    """ComissPublic com missões e histórico de auditoria."""

    missoes: list[FragMisEmbed] = []
    logs: list[ComissLogOut] = []


class ComissFechamento(BaseModel):
    soma: float
    previsao: float
    orcamento: float


class ComissAbertura(BaseModel):
    soma: float
    orcamento: float


class ComissSummaryTotal(BaseModel):
    soma_abertura: float
    soma_fechamento: float
    soma: float
    previsao: float
    orcamento: float


class ComissSummaryResponse(BaseModel):
    orcamento_id: int | None
    fechamento: ComissFechamento
    abertura: ComissAbertura
    total: ComissSummaryTotal
    comissionamentos: list[ComissPublic]


class ComissMissaoPreview(BaseModel):
    """Missão resumida usada no preview de exclusão de comissionamento."""

    id: int
    tipo_doc: str
    n_doc: str
    desc: str
    afast: datetime
    regres: datetime
    # Ids dos OUTROS comissionamentos fechados que recusariam a exclusão
    # (E8) por esta missão; vazio = ela não impede.
    bloqueada_por: list[int] = []


class ComissDeletePreview(BaseModel):
    missoes_count: int
    missoes: list[ComissMissaoPreview]


class ComissOutSchema(ComissReadSchema):
    dias_cumpridos: int = 0
    user: UserPublic
    missoes: list[FragMisSchema] = []
