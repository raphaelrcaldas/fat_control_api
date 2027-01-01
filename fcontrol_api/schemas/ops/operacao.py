"""Schemas do módulo Operações / Manobras / Exercícios."""

from datetime import date, datetime, time
from decimal import Decimal
from typing import Annotated, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    field_serializer,
    field_validator,
    model_validator,
)

from fcontrol_api.schemas.ops.redop import HoraZulu
from fcontrol_api.schemas.users import UserPublic

OperTipo = Literal['operacao', 'manobra', 'exercicio']
OperStatus = Literal['planejada', 'andamento', 'encerrada', 'cancelada']
ValorDiarias = Annotated[
    Decimal,
    Field(
        ge=0,
        max_digits=14,
        decimal_places=2,
        description='Valor alocado para as diárias, em reais',
    ),
]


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
    valor_diarias: ValorDiarias | None = None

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
    valor_diarias: ValorDiarias | None = None
    redop_referencia: HoraZulu | None = Field(
        default=None,
        description='Hora de referência do REDOP, em Zulu (UTC), sem fuso',
    )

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


class PeriodoPessoal(BaseModel):
    """Função, situação e período de um militar na operação."""

    func: FuncPessoal = Field(description='Função na operação')
    sit: SitPessoal = Field(
        description=(
            'Situação financeira: `d` diária, `g` gratificação de '
            'representação, `c` comissionado'
        )
    )
    data_ingresso: date = Field(description='Primeiro dia na operação')
    data_regresso: date = Field(
        description='Último dia na operação, incluído na contagem'
    )

    @model_validator(mode='after')
    def _periodo(self) -> 'PeriodoPessoal':
        if self.data_regresso < self.data_ingresso:
            raise ValueError(
                'data_regresso deve ser maior ou igual a data_ingresso'
            )
        return self


class OperacaoPessoalIn(PeriodoPessoal):
    user_id: int = Field(description='Id do militar (usuário)')


class OperacaoPessoalLote(PeriodoPessoal):
    """Vários militares com a mesma função, situação e período."""

    user_ids: list[int] = Field(
        min_length=1,
        max_length=200,
        description='Ids dos militares (usuários), sem repetição',
    )

    @field_validator('user_ids')
    @classmethod
    def _sem_repetidos(cls, ids: list[int]) -> list[int]:
        if len(set(ids)) != len(ids):
            raise ValueError('user_ids não aceita ids repetidos')
        return ids


class PessoalLoteResult(BaseModel):
    adicionados: int = Field(description='Quantos militares entraram')


class PessoalFaltante(BaseModel):
    """Quem voou na operação e não tem período nela."""

    user_id: int = Field(description='Id do militar (usuário)')
    p_g: str = Field(description='Sigla do posto ou graduação atual')
    nome_guerra: str
    primeiro_voo: date = Field(
        description='Data (Zulu) da primeira etapa voada na operação'
    )
    ultimo_voo: date = Field(
        description='Data (Zulu) da última etapa voada na operação'
    )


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

    horas: int = Field(description='Tempo de voo das etapas, em minutos')
    etapas: int = Field(description='Etapas associadas')
    anv: int = Field(description='Aeronaves distintas')
    pax: int = Field(description='Passageiros transportados')
    carga: int = Field(description='Carga transportada, em kg')
    comb: int = Field(description='Combustível consumido, em litros')
    lub: float = Field(description='Lubrificante consumido, em litros')
    missoes: int = Field(description='Missões distintas')
    modelos: int = Field(
        description='Modelos de aeronave distintos, sem simulador'
    )
    pqd: int = Field(description='Paraquedistas lançados')
    comb_transf: int = Field(
        description='Combustível transferido em voo (REVO), em litros'
    )
    heavy_qtd: int = Field(description='Cargas heavy lançadas')
    cds_qtd: int = Field(description='Cargas CDS lançadas')
    peso_lancado: int = Field(
        description='Peso total das cargas lançadas, em kg'
    )


class EsforcoRow(BaseModel):
    esf_aer_id: int
    descricao: str
    etapas: int = Field(description='Etapas com esse esforço aéreo')
    horas: int = Field(
        description='Tempo de voo nesse esforço aéreo, em minutos'
    )


class EsforcoBloco(BaseModel):
    rows: list[EsforcoRow]
    total_etapas: int = Field(
        description='Soma das linhas: etapa com dois esforços conta duas vezes'
    )
    total_horas: int = Field(description='Soma das linhas, em minutos')


class SeboMilitar(BaseModel):
    trip_id: int = Field(description='Id do tripulante')
    p_g: str = Field(description='Sigla do posto ou graduação atual')
    nome_guerra: str = Field(description='Nome de guerra')
    oper: str = Field(
        description=(
            'Operacionalidade atual, não a da época: in (instrutor), op '
            '(operacional), ba (básico) ou al (aluno)'
        )
    )


class SeboRow(SeboMilitar):
    """Tripulante com o voado na operação em todas as funções."""

    nome: str = Field(
        description='Posto e nome de guerra; prefira p_g e nome_guerra'
    )
    func: str = Field(
        description=(
            'Código da função com mais etapas voadas na operação; no empate, '
            'a do cadastro'
        )
    )
    etapas: int = Field(
        description='Etapas voadas na operação, em todas as funções'
    )
    horas: int = Field(
        description=(
            'Tempo de voo na operação, em todas as funções, em minutos'
        )
    )


class SeboFuncaoRow(SeboMilitar):
    """Tripulante com o voado na operação numa função."""

    antiguidade: int = Field(
        description='Posição por antiguidade; menor é mais antigo'
    )
    etapas: int = Field(description='Etapas voadas nessa função')
    horas: int = Field(description='Tempo de voo nessa função, em minutos')
    posicoes: dict[str, int] = Field(
        description=(
            'Tempo de voo, em minutos, por posição a bordo (ex.: 1P, 2P, '
            'IN, AL); só as posições em que voou'
        )
    )


class SeboFuncao(BaseModel):
    func: str = Field(description='Código da função exercida a bordo')
    militares: list[SeboFuncaoRow] = Field(
        description='Quem voou nessa função, na ordem do pau de sebo'
    )


class OperacaoDetail(OperacaoResumo):
    obs: str | None
    valor_diarias: Decimal | None = Field(
        description=(
            'Valor alocado para as diárias, em reais; nulo se não informado'
        )
    )
    redop_referencia: time | None = Field(
        description=(
            'Hora de referência do REDOP, em Zulu (UTC); nula se nunca foi '
            'escolhida'
        )
    )
    created_at: datetime
    kpis: OperacaoKpis
    esforco: EsforcoBloco
    sebo: list[SeboRow] | None = Field(
        description=(
            'Horas por tripulante, somando as funções; nulo para quem não '
            'pode ver o pau de sebo'
        )
    )
    sebo_funcoes: list[SeboFuncao] | None = Field(
        description=(
            'Horas por tripulante em cada função; quem voou em duas aparece '
            'nas duas. Nulo para quem não pode ver o pau de sebo'
        )
    )

    @field_serializer('valor_diarias')
    def _valor_como_numero(self, v: Decimal | None) -> float | None:
        return None if v is None else float(v)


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
