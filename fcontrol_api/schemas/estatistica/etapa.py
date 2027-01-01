from datetime import UTC, date, datetime, time
from typing import Annotated, Literal, Self

from fastapi import Body
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    field_validator,
    model_validator,
)

from fcontrol_api.schemas.users import ANTIGUIDADE_DESC
from fcontrol_api.utils.path_ids import INTEGER_MAX, SMALLINT_MAX

# Janela da data de uma etapa: de 2020 ate hoje no dia UTC.
#
# Etapa registra voo que ja aconteceu: data futura nao existe por regra de
# negocio (decisao de 2026-12-09) — somaria horas nao voadas nos paineis.
# Data e horarios da etapa sao Zulu: o teto e o dia UTC, nao o de Brasilia.
# Com o dia local, um voo que pousa depois das 21h (ja com data Zulu do dia
# seguinte) seria recusado ate a meia-noite local.
# O piso acompanha o resto da estatistica, que ja trata 2020 como inicio
# (`AnoRef = Query(ge=2020)` em indicadores e esf_aer;
# `ck_alocado_anoref_min` no banco). Sem ele, um erro de digitacao gravou
# uma etapa no ano 0006: ela some dos paineis mas continua na listagem por
# janela de data — dado fantasma que ninguem audita. O `min`/`max` do
# `<input type="date">` fecha so a porta do navegador.
ETAPA_ANO_MIN = 2020

# Matricula nao tem caractere de controle; o NUL derruba a consulta (500)
SEM_CONTROLE = r'^[^\x00-\x1f\x7f-\x9f]*$'


def validar_data_etapa(valor: date) -> date:
    """Rejeita ano anterior a 2020 e data posterior a hoje (dia UTC)."""
    if valor.year < ETAPA_ANO_MIN:
        msg = (
            f'Data fora do intervalo esperado: o ano deve ser a partir de '
            f'{ETAPA_ANO_MIN} (recebido {valor.year}).'
        )
        raise ValueError(msg)
    hoje = datetime.now(UTC).date()
    if valor > hoje:
        msg = (
            'A data da etapa não pode ser posterior a hoje '
            f'({hoje.strftime("%d/%m/%Y")}).'
        )
        raise ValueError(msg)
    return valor


class EtapaBase(BaseModel):
    """Campos compartilhados entre entrada e saida."""

    data: date
    origem: str = Field(min_length=4, max_length=4)
    destino: str = Field(min_length=4, max_length=4)
    dep: time
    arr: time
    tvoo: int = Field(ge=5)
    anv: str = Field(max_length=4, pattern=SEM_CONTROLE)
    pousos: int = Field(ge=0, le=32767)
    tow: int | None = Field(None, gt=0, le=INTEGER_MAX)
    pax: int | None = Field(None, ge=0, le=32767)
    carga: int | None = Field(None, ge=0, le=32767)
    comb: int | None = Field(None, gt=0, le=32767)
    lub: float | None = Field(None, ge=0, le=9999.9)
    nivel: str | None = Field(None, pattern=r'^\d{3}$')
    sagem: bool
    parte1: bool
    obs: str | None

    @field_validator('data')
    @classmethod
    def validate_data(cls, v: date) -> date:
        return validar_data_etapa(v)

    @model_validator(mode='after')
    def validate_tvoo(self) -> Self:
        """Valida consistencia de tvoo com dep/arr.

        Regra: a etapa nao pode atravessar o dia. arr DEVE ser
        > dep, com unica excecao: arr == 00:00 representa 24:00
        (fim do dia). Voos como 23:00->01:00 precisam ser
        divididos em 23:00->00:00 e 00:00->01:00.
        """
        dep_min = self.dep.hour * 60 + self.dep.minute
        arr_min = self.arr.hour * 60 + self.arr.minute
        # 00:00 no arr representa fim do dia (1440 min)
        if arr_min == 0 and dep_min > 0:
            arr_min = 1440
        if arr_min <= dep_min:
            msg = (
                'Etapa não pode atravessar o dia. O horário de pouso deve '
                'ser maior que o de decolagem (00:00 é aceito como fim do '
                'dia).'
            )
            raise ValueError(msg)
        expected = arr_min - dep_min
        if self.tvoo != expected:
            msg = (
                f'Tempo de voo ({self.tvoo} min) não confere com o '
                f'intervalo decolagem/pouso ({expected} min)'
            )
            raise ValueError(msg)
        return self


class EtapaOut(BaseModel):
    """Schema de saida para listagem de etapas."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    data: date
    origem: str
    destino: str
    dep: time
    arr: time
    tvoo: int
    anv: str
    pousos: int
    sagem: bool
    parte1: bool
    obs: str | None
    tow: int | None = None
    pax: int | None = None
    carga: int | None = None
    comb: int | None = None
    lub: float | None = None
    nivel: str | None = None
    tripulantes: list['TripEtapaOut'] = []
    oi_etapas: list['OIEtapaOut'] = []
    pqd: list['PqdEtapaOut'] = []
    revo: list['RevoEtapaOut'] = []
    heavy_cds: list['HeavyCdsEtapaOut'] = []


class MissaoComEtapasOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    titulo: str | None
    obs: str | None
    is_simulador: bool = False
    etapas: list[EtapaOut]


class MissaoPendenteOut(BaseModel):
    """Missao com etapas pendentes de verificacao (SAGEM / Parte 1)."""

    missao_id: int
    titulo: str | None
    # Etapa pendente mais antiga da missao: e nela que o alerta da tela
    # abre o editor.
    etapa_id: int
    # Intervalo das etapas PENDENTES (nao de todas as da missao) — deixa a
    # tela decidir se a pendencia caiu fora da janela que ela exibe.
    primeira_data: date
    ultima_data: date
    total: int
    # Trigramas da dupla, por antiguidade; preenchido so quando
    # `is_simulador=true` (rotulo do chip, pois o titulo e sempre igual).
    trigramas: list[str] = Field(default_factory=list)


class EtapasPendentesOut(BaseModel):
    """Resumo de pendencias da org ativa, independente do filtro da tela."""

    total: int
    total_missoes: int
    # Truncada em `limit`; `total_missoes` diz quantas existem ao todo.
    missoes: list[MissaoPendenteOut]


class TripEtapaOut(BaseModel):
    """Tripulante vinculado a uma etapa."""

    trip_id: int
    trig: str
    nome_guerra: str
    p_g: str
    func: str
    func_bordo: str
    ant: int
    ult_promo: Annotated[date | None, Body()]
    ant_rel: int | None
    antiguidade: int = Field(description=ANTIGUIDADE_DESC)


class OIEtapaOut(BaseModel):
    """Ordem de Instrucao vinculada a uma etapa."""

    esf_aer_id: int
    tipo_missao_id: int
    esf_aer: str
    tipo_missao_cod: str
    reg: str
    tvoo: int


class PqdEtapaOut(BaseModel):
    """Lancamento de paraquedista vinculado a uma etapa."""

    model_config = ConfigDict(from_attributes=True)

    tipo: str
    qtd: int


class RevoEtapaOut(BaseModel):
    """Reabastecimento aereo vinculado a uma etapa."""

    model_config = ConfigDict(from_attributes=True)

    comb_transf: int


class HeavyCdsEtapaOut(BaseModel):
    """Lancamento de carga pesada (heavy/cds) vinculado a uma etapa."""

    model_config = ConfigDict(from_attributes=True)

    tipo: str
    peso: int
    dist: int
    radial: int


class EtapaDetailOut(EtapaOut):
    """Detalhe completo de uma etapa.

    Os campos de carga/combustivel/nivel migraram para `EtapaOut`
    (consumidores externos precisam deles ja na listagem). Este
    schema segue existindo como o contrato do detalhe: identico a
    EtapaOut hoje, mas o ponto de extensao se o detalhe voltar a
    divergir da listagem.
    """


class MissaoComEtapasDetailOut(BaseModel):
    """Missao com etapas em detalhe completo (uso no editor)."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    titulo: str | None
    obs: str | None
    is_simulador: bool = False
    etapas: list[EtapaDetailOut]


class TripEtapaIn(BaseModel):
    """Tripulante a vincular em uma etapa."""

    # Faixa da coluna: fora dela o asyncpg estoura (500)
    trip_id: int = Field(ge=-INTEGER_MAX - 1, le=INTEGER_MAX)
    func: str
    func_bordo: str


_POSICOES_PILOTO = frozenset({'1P', '2P', 'IN', 'AL'})


def _check_tripulantes(tripulantes: list[TripEtapaIn]) -> None:
    """Tripulante unico por etapa e posicoes de piloto sem repeticao."""
    seen: set[str] = set()
    seen_trips: set[int] = set()
    for t in tripulantes:
        if t.trip_id in seen_trips:
            msg = (
                'Tripulante repetido na mesma etapa: '
                'escolha apenas uma função por tripulante'
            )
            raise ValueError(msg)
        seen_trips.add(t.trip_id)
        if t.func_bordo in _POSICOES_PILOTO:
            if t.func_bordo in seen:
                msg = f'Posição de piloto duplicada: {t.func_bordo}'
                raise ValueError(msg)
            seen.add(t.func_bordo)


class OIEtapaIn(BaseModel):
    """Ordem de Instrucao a vincular em uma etapa."""

    # Faixa das colunas (SMALLINT)
    esf_aer_id: int = Field(ge=-SMALLINT_MAX - 1, le=SMALLINT_MAX)
    tipo_missao_id: int = Field(ge=-SMALLINT_MAX - 1, le=SMALLINT_MAX)
    reg: str = Field(pattern=r'^[dnv]$')
    tvoo: int = Field(gt=0, le=32767)


class PqdEtapaIn(BaseModel):
    """Lancamento de paraquedista a vincular em uma etapa.

    `qtd = 0` e um lancamento **em branco**: a passagem foi voada e
    todo o procedimento executado, mas nada foi largado (simulado).
    O registro existe para o procedimento contar; nos indicadores
    ele soma zero paraquedista.
    """

    tipo: Literal['VTC', 'LV', 'PREC', 'LIVRE']
    qtd: int = Field(ge=0, le=32767)


class RevoEtapaIn(BaseModel):
    """Reabastecimento aereo a vincular em uma etapa."""

    comb_transf: int = Field(ge=1, le=32767)


class HeavyCdsEtapaIn(BaseModel):
    """Lancamento de carga pesada a vincular em uma etapa.

    `peso = 0` e um lancamento **em branco**: a passagem foi voada e
    todo o procedimento executado, mas nada foi largado (simulado).
    Sem largada nao existe ponto de impacto, entao `dist`/`radial`
    tambem vem 0 — e a contagem de cargas lancadas nos indicadores
    ignora essas linhas.
    """

    tipo: Literal['heavy', 'cds']
    peso: int = Field(ge=0, le=32767)
    dist: int = Field(ge=0, le=32767)
    radial: int = Field(ge=0, lt=360)

    @model_validator(mode='after')
    def validate_ponto_impacto(self) -> Self:
        """Em branco nao tem ponto de impacto; com largada, dist >= 1."""
        if self.peso == 0 and (self.dist != 0 or self.radial != 0):
            msg = 'Lançamento em branco (peso 0) deve ter dist e radial 0.'
            raise ValueError(msg)
        if self.peso > 0 and self.dist < 1:
            msg = 'Lançamento com carga deve ter distância de no mínimo 1 m.'
            raise ValueError(msg)
        return self


class EtapaCreate(EtapaBase):
    """Schema de criacao de etapa com tripulantes."""

    # Missao.id e SMALLINT: fora do int16 estoura no asyncpg (500)
    missao_id: int = Field(gt=0, le=32767)
    tripulantes: list[TripEtapaIn] = []
    oi_etapas: list[OIEtapaIn] = []
    pqd: list[PqdEtapaIn] = []
    revo: list[RevoEtapaIn] = []
    heavy_cds: list[HeavyCdsEtapaIn] = []

    @model_validator(mode='after')
    def validate_tripulantes(self) -> Self:
        if self.tripulantes:
            _check_tripulantes(self.tripulantes)
        return self


class EtapaCreateNested(EtapaBase):
    """Etapa para criacao aninhada dentro de uma missao.

    Espelha EtapaCreate mas SEM missao_id — a etapa sera vinculada
    a missao criada na mesma transacao.

    Nota: tvoo e herdado de EtapaBase e validado contra dep/arr pelo
    model_validator. Embora o banco compute tvoo via trigger, o
    payload o exige para validar a consistencia das OIs antes de
    persistir.
    """

    tripulantes: list[TripEtapaIn] = []
    oi_etapas: list[OIEtapaIn] = []
    pqd: list[PqdEtapaIn] = []
    revo: list[RevoEtapaIn] = []
    heavy_cds: list[HeavyCdsEtapaIn] = []

    @model_validator(mode='after')
    def validate_tripulantes(self) -> Self:
        if self.tripulantes:
            _check_tripulantes(self.tripulantes)
        return self


def _check_oi_sums(items, label: str) -> None:
    """Valida sum(oi.tvoo) == etapa.tvoo para cada item.

    Late-bound: usado pelos validadores de MissaoComEtapasCreate
    e MissaoComEtapasUpdate. Levanta ValueError descritivo com
    o indice + label do payload em conflito.
    """
    for idx, etapa in enumerate(items):
        if not etapa.oi_etapas:
            continue
        soma = sum(oi.tvoo for oi in etapa.oi_etapas)
        if soma != etapa.tvoo:
            msg = (
                f'{label}[{idx}]: a soma das Ordens de Instrução '
                f'({soma} min) não confere com o tempo de voo '
                f'({etapa.tvoo} min)'
            )
            raise ValueError(msg)


class MissaoComEtapasCreate(BaseModel):
    """Payload atomico: cria missao + etapas em uma transacao."""

    titulo: str | None = None
    obs: str | None = None
    is_simulador: bool = False
    etapas: list[EtapaCreateNested] = Field(min_length=1)

    @model_validator(mode='after')
    def validate_oi_sums(self) -> Self:
        """Valida soma OIs == tvoo para cada etapa do payload."""
        _check_oi_sums(self.etapas, 'etapa')
        return self


class EtapaUpdateNested(EtapaBase):
    """Etapa existente a ser atualizada dentro de uma missao.

    Espelha EtapaCreateNested mas com `id` obrigatorio. Usado no
    endpoint atomico PUT /missao/{id}/with-etapas. Semantica de
    "full replace": o cliente DEVE enviar todos os campos (e a
    lista completa de OIs/tripulantes — o servidor descarta as
    associacoes anteriores e regrava com o conteudo recebido).
    """

    id: int
    tripulantes: list[TripEtapaIn] = []
    oi_etapas: list[OIEtapaIn] = []
    pqd: list[PqdEtapaIn] = []
    revo: list[RevoEtapaIn] = []
    heavy_cds: list[HeavyCdsEtapaIn] = []

    @model_validator(mode='after')
    def validate_tripulantes(self) -> Self:
        if self.tripulantes:
            _check_tripulantes(self.tripulantes)
        return self


class MissaoComEtapasUpdate(BaseModel):
    """Payload atomico: atualiza missao + etapas em uma transacao.

    `delete_ids` lista etapas a remover. `update` traz etapas
    existentes com novos valores (replace de OIs/tripulantes).
    `create` insere novas etapas vinculadas a esta missao.
    `is_simulador` e imutavel apos a criacao — nao e aceito aqui.
    """

    titulo: str | None = None
    obs: str | None = None
    delete_ids: list[int] = Field(default_factory=list)
    update: list[EtapaUpdateNested] = Field(default_factory=list)
    create: list[EtapaCreateNested] = Field(default_factory=list)

    @model_validator(mode='after')
    def validate_payload(self) -> Self:
        """Valida unicidade, sem-interseccao e somas de OI."""
        update_ids = [e.id for e in self.update]
        if len(update_ids) != len(set(update_ids)):
            dupes = sorted({i for i in update_ids if update_ids.count(i) > 1})
            msg = f'IDs duplicados em update: {dupes}'
            raise ValueError(msg)
        overlap = set(update_ids) & set(self.delete_ids)
        if overlap:
            msg = (
                f'IDs não podem aparecer em update e '
                f'delete_ids ao mesmo tempo: {sorted(overlap)}'
            )
            raise ValueError(msg)
        _check_oi_sums(self.create, 'create')
        _check_oi_sums(self.update, 'update')
        return self


class EtapaUpdate(BaseModel):
    """Schema de atualizacao (campos opcionais).

    NAO herda de `EtapaBase`: os validadores de la nao valem aqui e
    precisam ser repetidos — mesma pegadinha ja documentada para o tvoo,
    que o router recalcula a mao.
    """

    data: date | None = None
    origem: str | None = Field(None, min_length=4, max_length=4)
    destino: str | None = Field(None, min_length=4, max_length=4)
    dep: time | None = None
    arr: time | None = None
    tvoo: int | None = Field(None, ge=5)
    anv: str | None = Field(None, max_length=4, pattern=SEM_CONTROLE)
    pousos: int | None = Field(None, ge=0, le=32767)
    tow: int | None = Field(None, gt=0, le=INTEGER_MAX)
    pax: int | None = Field(None, ge=0, le=32767)
    carga: int | None = Field(None, ge=0, le=32767)
    comb: int | None = Field(None, gt=0, le=32767)
    lub: float | None = Field(None, ge=0, le=9999.9)
    nivel: str | None = Field(None, pattern=r'^\d{3}$')
    sagem: bool | None = None
    parte1: bool | None = None
    obs: str | None = None
    tripulantes: list[TripEtapaIn] | None = None
    oi_etapas: list[OIEtapaIn] | None = None

    @field_validator('data')
    @classmethod
    def validate_data(cls, v: date | None) -> date | None:
        return v if v is None else validar_data_etapa(v)

    pqd: list[PqdEtapaIn] | None = None
    revo: list[RevoEtapaIn] | None = None
    heavy_cds: list[HeavyCdsEtapaIn] | None = None

    @model_validator(mode='after')
    def validate_tripulantes(self) -> Self:
        if self.tripulantes:
            _check_tripulantes(self.tripulantes)
        return self


class EtapaBulkFields(BaseModel):
    """Campos booleanos aceitos na atualizacao em lote."""

    sagem: bool | None = None
    parte1: bool | None = None

    @model_validator(mode='after')
    def validate_fields(self) -> Self:
        if self.sagem is None and self.parte1 is None:
            msg = 'Informe ao menos um campo para atualizar'
            raise ValueError(msg)
        return self


class EtapaBulkUpdate(BaseModel):
    """Atualiza flags de varias etapas numa unica transacao."""

    ids: list[int] = Field(min_length=1)
    data: EtapaBulkFields

    @model_validator(mode='after')
    def validate_ids(self) -> Self:
        if len(self.ids) != len(set(self.ids)):
            msg = 'IDs de etapas não podem se repetir'
            raise ValueError(msg)
        return self


class EtapaPublic(BaseModel):
    """Schema de resposta apos criar/atualizar."""

    model_config = ConfigDict(from_attributes=True)

    id: int


class EtapaDeleteOut(BaseModel):
    """Resposta da exclusao: informa se a missao foi removida junto."""

    missao_removida: bool


class MissaoCreate(BaseModel):
    titulo: str | None = None
    obs: str | None = None
    is_simulador: bool = False


class MissaoUpdate(BaseModel):
    titulo: str | None = None
    obs: str | None = None


class MissaoPublic(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    titulo: str | None
    obs: str | None
    is_simulador: bool = False
