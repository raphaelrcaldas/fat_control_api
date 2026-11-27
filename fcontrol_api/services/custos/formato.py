"""Formato v2 do cache de custos (missão e comissionamento).

Fonte única do contrato gravado em `FragMis.custos` e
`Comissionamento.cache_calc`. Toda escrita produz estes modelos e toda
leitura passa por eles: um JSONB que não valida não vira número na tela.
Dinheiro e diárias trafegam como texto decimal exato, na missão e no
agregado do comissionamento; a ordenação SQL do agregado converte o texto
(ver `services/comiss_listagem.py`).
"""

from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal
from enum import Enum
from typing import Annotated, Literal

from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    model_validator,
)

CENTAVO = Decimal('0.01')
DECIMO = Decimal('0.1')

Origem = Literal[
    'edicao', 'tarifa', 'formula', 'exclusao_comiss', 'reabertura', 'legado'
]
TipoLinha = Literal[
    'diaria', 'meia_diaria', 'gratificacao', 'acrescimo_pernoite'
]

FATORES: dict[str, Decimal] = {
    'diaria': Decimal('1'),
    'meia_diaria': Decimal('0.5'),
    'gratificacao': Decimal('0.02'),
    'acrescimo_pernoite': Decimal('1'),
}


def q(valor: Decimal) -> Decimal:
    """Quantiza a centavos (ROUND_HALF_UP, padrão BRL)."""
    return valor.quantize(CENTAVO, rounding=ROUND_HALF_UP)


def _decimo(valor: Decimal) -> Decimal:
    """Quantiza diárias a uma casa (ROUND_HALF_UP)."""
    return valor.quantize(DECIMO, rounding=ROUND_HALF_UP)


# A quantização depois da validação garante a forma canônica na saída
# ('95' e '1E+2' viram '95.00' e '100.00').
Dinheiro = Annotated[
    Decimal,
    Field(ge=0, allow_inf_nan=False, decimal_places=2),
    AfterValidator(q),
]
Diarias = Annotated[
    Decimal,
    Field(ge=0, allow_inf_nan=False, decimal_places=1),
    AfterValidator(_decimo),
]


def _so_texto(valor):
    """No agregado do comissionamento só texto (ou `Decimal`) é válido:
    um float JSON é o formato antigo e perde exatidão."""
    if not isinstance(valor, (str, Decimal)):
        raise ValueError('dinheiro e diárias do agregado são texto decimal')
    return valor


DinheiroTexto = Annotated[Dinheiro, BeforeValidator(_so_texto)]
DiariasTexto = Annotated[Diarias, BeforeValidator(_so_texto)]


def chave_combinacao(p_g: str | Enum, sit: str) -> str:
    """Chave canônica `p_g|sit`; aceita o enum ou o valor do posto."""
    pg = p_g.value if isinstance(p_g, Enum) else p_g
    return f'{pg}|{sit}'


class _Modelo(BaseModel):
    model_config = ConfigDict(extra='forbid', frozen=True)


class RefV2(_Modelo):
    tabela: Literal['diaria', 'soldo']
    id: int


class LinhaV2(_Modelo):
    data: date | None = None
    tipo: TipoLinha
    base: Dinheiro
    fator: Decimal = Field(allow_inf_nan=False)
    valor: Dinheiro
    ref: RefV2 | None = None

    @model_validator(mode='after')
    def _coerente(self):
        if self.fator != FATORES[self.tipo]:
            raise ValueError(f'fator {self.fator} inválido para {self.tipo}')
        if self.tipo == 'acrescimo_pernoite':
            if self.data is not None or self.ref is not None:
                raise ValueError('acréscimo de pernoite não tem data nem ref')
        else:
            if self.data is None or self.ref is None:
                raise ValueError(f'linha {self.tipo} exige data e ref')
            esperada = 'soldo' if self.tipo == 'gratificacao' else 'diaria'
            if self.ref.tabela != esperada:
                raise ValueError(f'linha {self.tipo} exige ref {esperada}')
        if self.valor != q(self.base * self.fator):
            raise ValueError('valor diverge de base × fator')
        return self


class CombinacaoPernoiteV2(_Modelo):
    grupo_pg: int | None
    # None só em cache convertido do legado (sem memória por dia).
    linhas: list[LinhaV2] | None
    subtotal: Dinheiro
    dias: int = Field(ge=0)
    diarias: Diarias

    @model_validator(mode='after')
    def _confere_linhas(self):
        if self.linhas is None:
            return self
        if self.subtotal != sum(
            (linha.valor for linha in self.linhas), Decimal(0)
        ):
            raise ValueError('subtotal diverge da soma das linhas')
        datas = {linha.data for linha in self.linhas if linha.data is not None}
        if self.dias != len(datas):
            raise ValueError('dias diverge das linhas')
        diarias = sum(
            (
                linha.fator
                for linha in self.linhas
                if linha.tipo in {'diaria', 'meia_diaria'}
            ),
            Decimal(0),
        )
        if self.diarias != diarias:
            raise ValueError('diárias diverge das linhas')
        return self


class PernoiteV2(_Modelo):
    cidade: int
    grupo_cid: int
    # None só no legado, que não registrava a origem do grupo.
    grupo_cid_padrao: bool | None
    data_ini: date
    data_fim: date
    meia_diaria: bool
    acrescimo: Dinheiro
    combinacoes: dict[str, CombinacaoPernoiteV2]

    @model_validator(mode='after')
    def _datas(self):
        if self.data_fim < self.data_ini:
            raise ValueError('pernoite com fim antes do início')
        for comb in self.combinacoes.values():
            for linha in comb.linhas or []:
                if linha.data is not None and not (
                    self.data_ini <= linha.data <= self.data_fim
                ):
                    raise ValueError('linha fora do período do pernoite')
        return self


class TotalCombinacaoV2(_Modelo):
    total: Dinheiro
    dias: int = Field(ge=0)
    diarias: Diarias
    acrescimo_missao: Dinheiro


class MetaV2(_Modelo):
    versao_formula: int = Field(ge=1)
    input_hash: str
    calculado_em: datetime
    origem: Origem


class CacheMissaoV2(_Modelo):
    model_config = ConfigDict(
        extra='forbid', frozen=True, populate_by_name=True
    )

    meta: MetaV2 = Field(alias='_meta')
    pernoites: dict[str, PernoiteV2]
    totais: dict[str, TotalCombinacaoV2]

    @model_validator(mode='after')
    def _somas(self):
        legado = self.meta.origem == 'legado'
        chaves = set(self.totais)
        for pnt in self.pernoites.values():
            if set(pnt.combinacoes) != chaves:
                raise ValueError('pernoite sem todas as combinações')
            for comb in pnt.combinacoes.values():
                if (comb.linhas is None) != legado:
                    raise ValueError('linhas ausentes fora do legado')
        for chave, total in self.totais.items():
            if not self.pernoites and total.acrescimo_missao:
                raise ValueError('missão sem pernoites não tem acréscimo')
            blocos = [p.combinacoes[chave] for p in self.pernoites.values()]
            subtotal = sum((b.subtotal for b in blocos), Decimal(0))
            if total.total != subtotal + total.acrescimo_missao:
                raise ValueError(f'total de {chave} diverge dos pernoites')
            if legado:
                continue
            if total.dias != sum(b.dias for b in blocos):
                raise ValueError(f'dias de {chave} diverge dos pernoites')
            if total.diarias != sum((b.diarias for b in blocos), Decimal(0)):
                raise ValueError(f'diárias de {chave} diverge')
        return self

    def dump(self) -> dict:
        return self.model_dump(mode='json', by_alias=True)


class ContribuicaoV2(_Modelo):
    missao_id: int
    dias: int = Field(ge=0)
    diarias: DiariasTexto
    valor: DinheiroTexto


class CacheComissV2(_Modelo):
    versao_formula: int = Field(ge=1)
    calculado_em: datetime
    dias_comp: int = Field(ge=0)
    diarias_comp: DiariasTexto
    vals_comp: DinheiroTexto
    modulo: bool
    completude: float = Field(ge=0, le=100, allow_inf_nan=False)
    missoes_count: int = Field(ge=0)
    cache_inconsistente: bool
    contribuicoes: list[ContribuicaoV2]

    @model_validator(mode='after')
    def _somas(self):
        ids = [c.missao_id for c in self.contribuicoes]
        if len(ids) != len(set(ids)):
            raise ValueError('missao_id repetido nas contribuições')
        if self.missoes_count != len(self.contribuicoes):
            raise ValueError('missoes_count diverge das contribuições')
        if self.dias_comp != sum(c.dias for c in self.contribuicoes):
            raise ValueError('dias_comp diverge das contribuições')
        soma = sum((c.valor for c in self.contribuicoes), Decimal(0))
        if self.vals_comp != q(soma):
            raise ValueError('vals_comp diverge das contribuições')
        diarias = sum((c.diarias for c in self.contribuicoes), Decimal(0))
        if self.diarias_comp != diarias:
            raise ValueError('diarias_comp diverge das contribuições')
        return self
