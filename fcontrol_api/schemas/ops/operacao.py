"""Schemas do módulo Operações / Manobras / Exercícios."""

from datetime import date, datetime, time
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from fcontrol_api.schemas.users import UserPublic

OperTipo = Literal['operacao', 'manobra', 'exercicio']
OperStatus = Literal['planejada', 'andamento', 'encerrada', 'cancelada']


# --------------------------------------------------------------------------- #
# Entrada
# --------------------------------------------------------------------------- #
class OperacaoCreate(BaseModel):
    nome: str = Field(min_length=1, max_length=120)
    tipo: OperTipo
    cidade_id: int
    data_inicio: date
    data_fim: date
    status: OperStatus = 'planejada'
    documento_referencia: str | None = Field(default=None, max_length=100)
    obs: str | None = None

    @model_validator(mode='after')
    def _periodo(self) -> 'OperacaoCreate':
        if self.data_fim < self.data_inicio:
            raise ValueError('O término deve ser igual ou posterior ao início')
        return self


class OperacaoUpdate(BaseModel):
    nome: str | None = Field(default=None, min_length=1, max_length=120)
    tipo: OperTipo | None = None
    cidade_id: int | None = None
    data_inicio: date | None = None
    data_fim: date | None = None
    status: OperStatus | None = None
    documento_referencia: str | None = Field(default=None, max_length=100)
    obs: str | None = None

    @model_validator(mode='after')
    def _sem_null_explicito(self) -> 'OperacaoUpdate':
        # PATCH parcial: campo ausente = não alterar. `null` explícito
        # em coluna NOT NULL estouraria no banco (500) — rejeita aqui.
        nao_nulaveis = (
            'nome',
            'tipo',
            'cidade_id',
            'data_inicio',
            'data_fim',
            'status',
        )
        for campo in nao_nulaveis:
            if campo in self.model_fields_set and getattr(self, campo) is None:
                raise ValueError(f'{campo} não pode ser nulo')
        return self


class AssociarEtapas(BaseModel):
    etapa_ids: list[int] = Field(min_length=1)


class AssociarResult(BaseModel):
    associadas: int
    bloqueadas: list[int]  # já vinculadas a outra operação


FuncPessoal = Literal['Tripulante', 'Apoio', 'Manutenção']
# Situação financeira — códigos herdados do cegep (d/g/c).
SitPessoal = Literal['d', 'g', 'c']


class OperacaoPessoalIn(BaseModel):
    user_id: int
    func: FuncPessoal
    sit: SitPessoal
    data_ingresso: date
    data_regresso: date

    @model_validator(mode='after')
    def _periodo(self) -> 'OperacaoPessoalIn':
        if self.data_regresso < self.data_ingresso:
            raise ValueError(
                'data_regresso deve ser maior ou igual a data_ingresso'
            )
        return self


# --------------------------------------------------------------------------- #
# Saída
# --------------------------------------------------------------------------- #
class CidadeMini(BaseModel):
    codigo: int
    nome: str
    uf: str

    model_config = ConfigDict(from_attributes=True)


class OperacaoResumo(BaseModel):
    """Identificação e período de uma operação.

    Base comum da linha-card e do detalhe: os dois expõem estes mesmos
    campos, na mesma ordem, e divergem só no que acrescentam depois.
    """

    id: int
    numero: int
    nome: str
    tipo: str
    status: str
    documento_referencia: str | None
    cidade: CidadeMini | None
    data_inicio: date
    data_fim: date
    dias: int


class OperacaoListItem(OperacaoResumo):
    """Linha-card da lista de operações (com agregados de voo)."""

    horas: int  # Σ tvoo em minutos (frontend formata HH:MM)
    etapas: int
    anv: int


class OperacaoTabCounts(BaseModel):
    todas: int
    andamento: int
    encerrada: int
    planejada: int
    cancelada: int


class OperacaoListResponse(BaseModel):
    items: list[OperacaoListItem]
    counts: OperacaoTabCounts


class OperacaoKpis(BaseModel):
    """Indicadores consolidados das etapas vinculadas à operação.

    Unidades: horas em minutos; carga e peso lançado em kg; combustível,
    combustível transferido e lubrificante em litros. Lançamentos de carga
    em branco (``peso = 0``) não entram nas quantidades de heavy/CDS.
    """

    horas: int  # Σ tvoo (min)
    etapas: int
    anv: int  # matrículas distintas
    pax: int
    carga: int  # carga transportada (kg)
    comb: int  # combustível consumido (L)
    lub: float  # lubrificante consumido (L) — decimal de uma casa na origem
    missoes: int  # missões distintas
    modelos: int  # modelos de aeronave distintos
    pqd: int  # paraquedistas lançados
    comb_transf: int  # combustível transferido em REVO (L)
    heavy_qtd: int  # cargas heavy lançadas
    cds_qtd: int  # cargas CDS lançadas
    peso_lancado: int  # peso total de cargas lançadas (kg)


class EsforcoRow(BaseModel):
    esf_aer_id: int
    descricao: str
    etapas: int
    horas: int  # Σ OIEtapa.tvoo (min)


class EsforcoBloco(BaseModel):
    rows: list[EsforcoRow]
    total_etapas: int
    total_horas: int


class SeboRow(BaseModel):
    trip_id: int
    nome: str
    func: str  # função predominante (PIL/COP/MEC/LOA/CMG)
    etapas: int
    horas: int  # Σ tvoo (min)


class OperacaoDetail(OperacaoResumo):
    obs: str | None
    created_at: datetime
    kpis: OperacaoKpis
    esforco: EsforcoBloco
    sebo: list[SeboRow]


class OperacaoEtapaRow(BaseModel):
    """Etapa associada (linha da tabela de etapas)."""

    id: int
    data: date
    origem: str
    destino: str
    anv: str
    esforco: str | None  # descrição(ões) de esforço aéreo
    tvoo: int
    dep: time
    arr: time
    # Opcionais na origem: a etapa pode ter sido lançada sem eles, e nulo
    # aqui é "não informado", não zero — o front distingue os dois.
    pax: int | None
    carga: int | None  # kg
    comb: int | None  # L
    lub: float | None  # L


class EtapaCandidata(BaseModel):
    id: int
    data: date
    origem: str
    destino: str
    anv: str
    missao_id: int
    tvoo: int
    dep: time
    arr: time
    bloqueada: bool  # já vinculada a outra operação (1:N)
    operacao_atual: int | None


class OperacaoPessoalOut(BaseModel):
    id: int
    user: UserPublic
    func: FuncPessoal
    sit: SitPessoal
    data_ingresso: date
    data_regresso: date
    dias: int
