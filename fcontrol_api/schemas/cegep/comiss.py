from datetime import date, datetime
from decimal import Decimal
from typing import Literal, Optional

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


class ComissSchema(ComissReadSchema):
    """Contrato de escrita; registros legados usam ComissReadSchema."""

    qtd_aj_ab: float = Field(ge=0, allow_inf_nan=False)
    valor_aj_ab: Decimal = Field(ge=0, max_digits=14, decimal_places=2)
    qtd_aj_fc: float = Field(ge=0, allow_inf_nan=False)
    valor_aj_fc: Decimal = Field(ge=0, max_digits=14, decimal_places=2)
    dias_cumprir: int | None = Field(default=None, ge=0)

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
