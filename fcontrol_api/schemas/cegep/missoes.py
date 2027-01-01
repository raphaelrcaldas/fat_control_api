from datetime import date, datetime
from typing import Annotated, Literal, Optional

from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    NaiveDatetime,
)

from fcontrol_api.enums.posto_grad import PostoGradEnum
from fcontrol_api.schemas.cegep.custos import SituacaoCusto
from fcontrol_api.schemas.cidade import CidadeSchema
from fcontrol_api.schemas.etiquetas import EtiquetaSchema
from fcontrol_api.schemas.users import UserPublic
from fcontrol_api.utils.sanitize import TextoLivre, TextoMultilinha

# O número do documento é armazenado com zero-padding à esquerda de no
# mínimo 3 dígitos (ex.: '036'), sem truncar os maiores (ex.: '1999') —
# há ordens reais de 4 dígitos. Espelha o padStart(3) do frontend.
N_DOC_WIDTH = 3

StatusMissao = Literal['regular', 'pendente']


def normalizar_n_doc(v) -> str:
    """Normaliza o número do documento para string com zero-padding.

    Aceita int ou str, valida que são apenas dígitos e aplica padding à
    esquerda de no mínimo `N_DOC_WIDTH` (sem truncar valores maiores).
    Fonte única usada na escrita e nos filtros, garantindo que o valor
    persistido e o buscado coincidam.
    """
    s = str(v).strip()
    if not s.isdigit():
        raise ValueError('Número do documento deve conter apenas dígitos')
    return s.zfill(N_DOC_WIDTH)


NumDoc = Annotated[str, BeforeValidator(normalizar_n_doc)]


class MissoesFilterParams(BaseModel):
    """
    Parâmetros de filtro e paginação para missões.

    Validação de entrada para prevenir SQL injection e DoS attacks.
    Todos os parâmetros são opcionais exceto page e per_page.
    """

    tipo_doc: Optional[str] = Field(
        None,
        max_length=50,
        description="Tipo(s) do documento (ex: 'om,os')",
    )

    n_doc: Optional[NumDoc] = Field(None, description='Número do documento')

    tipo: Optional[str] = Field(
        None,
        max_length=50,
        description="Tipo(s) da missão, separados por vírgula (ex: 'adm,opr')",
    )

    user_search: Optional[str] = Field(
        None,
        max_length=100,
        description='Nome de guerra para busca (busca parcial)',
    )

    city: Optional[str] = Field(
        None, max_length=100, description='Nome da cidade (busca parcial)'
    )

    ini: Optional[date] = Field(
        None, description='Data inicial de afastamento (filtro >= ini)'
    )

    fim: Optional[date] = Field(
        None, description='Data final de regresso (filtro <= fim)'
    )

    etiqueta_ids: Optional[str] = Field(
        None,
        pattern=r'^[\d,\s]+$',
        max_length=200,
        description="IDs de etiquetas separados por vírgula (ex: '1,2,3')",
    )

    internacional: Optional[bool] = Field(
        None, description='Só internacionais (true) ou só nacionais (false)'
    )

    status: Optional[StatusMissao] = Field(
        None,
        description='Só missões regulares (regular) ou pendentes (pendente)',
    )

    page: int = Field(1, ge=1, description='Número da página (inicia em 1)')

    per_page: int = Field(
        20,
        ge=1,
        le=100,
        description='Itens por página (máximo 100 para prevenir DoS)',
    )

    model_config = ConfigDict(
        str_strip_whitespace=True,
        validate_assignment=True,
    )


class PernoiteFragMis(BaseModel):
    id: Optional[int] = None
    frag_id: Optional[int] = None
    acrec_desloc: bool
    data_ini: date
    data_fim: date
    meia_diaria: bool
    obs: TextoMultilinha
    cidade_id: int
    cidade: CidadeSchema
    model_config = ConfigDict(from_attributes=True)


class CidadePernoiteSchema(CidadeSchema):
    """Cidade com métricas de uso em pernoites (busca ranqueada)."""

    usos: int
    mais_usada: bool


class CustoVal(BaseModel):
    valor: float
    qtd: float


class CustoPernoiteOut(BaseModel):
    """Custo calculado de um pernoite para um pg+sit específico."""

    subtotal: float = 0
    ac_desloc: float = 0
    vals: list[CustoVal] = []
    dias: int = 0


class PernoiteWithCusto(PernoiteFragMis):
    """PernoiteFragMis com campos de custo calculados por custo_missao."""

    gp_cid: int = 3
    custo: CustoPernoiteOut | None = None


class UserFragMis(BaseModel):
    id: Optional[int] = None
    frag_id: Optional[int] = None
    user_id: int
    p_g: PostoGradEnum
    sit: Literal['c', 'd', 'g']
    user: UserPublic

    model_config = ConfigDict(from_attributes=True)


class PostoMissaoInput(BaseModel):
    user_id: int
    sit: Literal['c', 'd', 'g'] | None = Field(
        default=None,
        description=(
            'Situação na missão: `c` comissionado, `d` diária, `g` '
            'gratificação de representação. Omita enquanto não escolhida: '
            'vale a regra de `c` e `d`.'
        ),
    )


class PostosMissaoInput(BaseModel):
    missao_id: int | None = Field(
        default=None,
        description=(
            'Missão em edição. Militar que já está nela, sem promoção '
            'registrada até o afastamento, mantém o posto gravado. Ela não '
            'conta como conflito.'
        ),
    )
    afast: NaiveDatetime = Field(
        description='Afastamento, no horário local, sem fuso.'
    )
    regres: NaiveDatetime = Field(
        description='Regresso, no horário local, sem fuso.'
    )
    meia_diaria_regresso: bool = Field(
        default=False,
        description=(
            'Há pernoite com meia diária terminando na data do regresso, que '
            'então também é paga em `c` e `d` e conflita com missão que '
            'comece nesse dia.'
        ),
    )
    militares: list[PostoMissaoInput] = Field(min_length=1, max_length=100)


class PendenciaMilitarOut(BaseModel):
    texto: str = Field(description='Texto pronto para mostrar ao usuário.')
    missao_id: int | None = Field(
        default=None,
        description=(
            'Missão em conflito, para abrir. Nulo quando é de outra '
            'organização, que o texto só identifica pela sigla.'
        ),
    )
    comiss_id: int | None = Field(
        default=None,
        description='Comissionamento fechado que cobre o período, para abrir.',
    )


class PostoMissaoOut(BaseModel):
    user_id: int
    p_g: PostoGradEnum | None = Field(
        default=None,
        description='Posto na data do afastamento; nulo se não há como obter.',
    )
    aviso: str | None = Field(
        default=None,
        description='Sobre o posto. Texto pronto para mostrar ao usuário.',
    )
    pendencias: list[PendenciaMilitarOut] = Field(
        default=[],
        description=(
            'Outras missões no período e falta de comissionamento. Qualquer '
            'uma impede a gravação.'
        ),
    )
    bloqueia: bool = Field(
        default=False,
        description=(
            'A gravação recusa o militar neste período. O motivo está em '
            '`aviso`, em `pendencias` ou nos dois.'
        ),
    )
    atualizar_historico: bool = Field(
        default=False,
        description=(
            'O histórico de promoções do militar está incompleto ou diverge '
            'do cadastro ou da missão, e precisa ser conferido.'
        ),
    )


class FragMisSchema(BaseModel):
    id: Optional[int] = None
    n_doc: NumDoc
    tipo_doc: Literal['os', 'om']
    indenizavel: bool
    acrec_desloc: bool
    internacional: bool = False
    status: StatusMissao = Field(
        default='regular',
        description=(
            'Situação da missão: regular ou pendente (há pendência a '
            'resolver). Não altera valores. Na edição, omitir mantém o '
            'valor gravado.'
        ),
    )
    afast: datetime
    regres: datetime
    desc: TextoLivre
    obs: TextoMultilinha
    tipo: Literal['adm', 'tal', 'opr']
    pernoites: list[PernoiteFragMis]
    users: list[UserFragMis] = []
    etiquetas: list[EtiquetaSchema] = []

    model_config = ConfigDict(from_attributes=True)


class FragMisEmbed(FragMisSchema):
    """FragMis embarcado em comiss/financeiro — sem users, custo incluso."""

    # Herdado de FragMisSchema, mas omitido do payload financeiro: o item
    # de pagamento já expõe `user_mis`; a lista `users` seria redundante.
    users: list[UserFragMis] = Field(default=[], exclude=True)
    pernoites: list[PernoiteWithCusto] = []
    dias: int = 0
    diarias: float = 0
    valor_total: float = 0
    qtd_ac: int = 0
    # True quando a situação do custo do pg+sit lido não é `ok`.
    custo_inconsistente: bool = False
    situacao_custo: SituacaoCusto = 'ok'


class MissaoLogOut(BaseModel):
    id: int
    user: UserPublic
    action: str
    before: dict | None
    after: dict | None
    timestamp: datetime

    model_config = ConfigDict(from_attributes=True)


class CustoRefOut(BaseModel):
    """Referência (diária ou soldo) usada numa parcela do custo."""

    tabela: Literal['diaria', 'soldo']
    id: int


class CustoParcelaOut(BaseModel):
    """Linhas consecutivas de um pernoite com mesmo tipo, valor e ref.

    `qtd` é o número de linhas (dias, para diária, meia e gratificação);
    o acréscimo do pernoite é uma parcela sem datas nem ref.
    `valor_unit` é o valor de cada linha, já com o fator (a meia diária
    vem pela metade): `qtd × valor_unit = total`.
    """

    tipo: Literal[
        'diaria', 'meia_diaria', 'gratificacao', 'acrescimo_pernoite'
    ]
    qtd: int
    valor_unit: float
    total: float
    data_ini: date | None = None
    data_fim: date | None = None
    ref: CustoRefOut | None = None


class CustoCombinacaoPernoiteOut(BaseModel):
    """Custo por militar de uma combinação num pernoite, e o do grupo."""

    chave: str
    p_g: PostoGradEnum
    sit: Literal['c', 'd', 'g']
    qtd: int
    subtotal: float
    # subtotal × qtd
    total: float
    dias: int
    diarias: float
    # Primeira e última data das linhas; None no legado e sem dias pagos.
    dia_ini: date | None = None
    dia_fim: date | None = None
    # Vazio no cache legado (sem memória por dia).
    parcelas: list[CustoParcelaOut] = []


class CustoCidadeOut(BaseModel):
    nome: str
    uf: str


class CustoPernoiteResumoOut(BaseModel):
    """Pernoite do cache gravado, com as combinações dos militares atuais."""

    id: int
    # None se a cidade calculada não é mais a de nenhum pernoite da missão
    # (dados alterados depois do cálculo).
    cidade: CustoCidadeOut | None = None
    data_ini: date
    data_fim: date
    grupo_cid: int
    # Acréscimo por militar, já incluído no subtotal das combinações que o
    # recebem (não soma de novo no `total`).
    acrescimo: float
    total: float
    combinacoes: list[CustoCombinacaoPernoiteOut] = []


class CustoMilitarOut(BaseModel):
    user_id: int
    p_g: PostoGradEnum
    nome_guerra: str
    sit: Literal['c', 'd', 'g']
    chave: str
    situacao: SituacaoCusto
    total: float
    dias: int
    diarias: float
    acrescimo_missao: float


class CustoSituacaoOut(BaseModel):
    sit: Literal['c', 'd', 'g']
    qtd: int
    # Inclui o `acrescimo` (da missão) dos militares do grupo.
    total: float
    acrescimo: float


class MissaoCustosOut(BaseModel):
    """Resumo do custo gravado da missão, com as somas prontas.

    Lido do cache, sem recálculo. Com `estrutura_invalida` não há valores:
    `total` é None e as listas vêm vazias, nunca parciais. Missão sem
    pernoites: `pernoites` vazio, total zero e os militares zerados.
    """

    situacao: SituacaoCusto
    # None no cache legado ou ausente.
    calculado_em: datetime | None = None
    versao_formula: int | None = None
    congelada: bool = False
    # Cache v1 convertido: sem memória por dia (`parcelas` vazias).
    legado: bool = False
    total: float | None = None
    por_situacao: list[CustoSituacaoOut] = []
    militares: list[CustoMilitarOut] = []
    pernoites: list[CustoPernoiteResumoOut] = []


class MissaoDetail(FragMisSchema):
    """FragMis com histórico de auditoria."""

    logs: list[MissaoLogOut] = []
    # True quando o cache de custos não está `ok` frente aos dados atuais
    # da missão (ver `custos.integridade.avaliar_cache`).
    custo_inconsistente: bool = False
    situacao_custo: SituacaoCusto = 'ok'
    # Só de saída. O model `FragMis.custos` é o JSONB bruto do cache, então
    # este schema não pode ser validado direto do ORM (ver `get_missao`).
    custos: MissaoCustosOut | None = None


# ============ SIMULAÇÃO DE CUSTO (planejamento, sem persistência) ============


class SimulacaoPernoiteIn(BaseModel):
    """Pernoite genérico de uma simulação (sem cidade/obs, só o cálculo)."""

    data_ini: date
    data_fim: date
    cidade_id: int = Field(gt=0, description='Código da cidade do pernoite')
    meia_diaria: bool
    acrec_desloc: bool


class SimulacaoCombinacaoIn(BaseModel):
    """Combinação genérica posto/graduação + situação + quantidade."""

    p_g: PostoGradEnum
    sit: Literal['c', 'd', 'g']
    qtd: int = Field(ge=1, le=500, description='Nº de militares na combinação')


class SimulacaoInput(BaseModel):
    """Payload de simulação de custo de missão planejada.

    Nada persiste: o usuário informa pernoites e combinações genéricas
    (posto + situação + quantidade) e recebe o custo estimado. Não há
    período de missão (afast/regres) — só as datas dos pernoites importam
    para o cálculo. Exige ao menos um pernoite e uma combinação.
    """

    acrec_desloc: bool = Field(
        description='Acréscimo de deslocamento global da missão (R$ 95)'
    )
    pernoites: list[SimulacaoPernoiteIn] = Field(min_length=1, max_length=50)
    combinacoes: list[SimulacaoCombinacaoIn] = Field(
        min_length=1, max_length=50
    )


class SimulacaoValOut(BaseModel):
    """Valor unitário agregado (diária ou 2% de soldo) e sua quantidade."""

    valor: float
    qtd: float


class SimulacaoPernoiteCombOut(BaseModel):
    """Extrato de uma combinação dentro de um pernoite (custo por militar)."""

    p_g: PostoGradEnum
    sit: str
    vals: list[SimulacaoValOut] = []
    subtotal: float = 0


class SimulacaoPernoiteOut(BaseModel):
    """Extrato de um pernoite da simulação."""

    indice: int
    cidade_id: int
    grupo_cid: int
    data_ini: date
    data_fim: date
    dias: int
    ac_desloc: float
    combinacoes: list[SimulacaoPernoiteCombOut] = []


class SimulacaoCombinacaoOut(BaseModel):
    """Total de uma combinação: custo unitário (com R$95 global) × qtd."""

    p_g: PostoGradEnum
    sit: str
    qtd: int
    valor_unitario: float
    subtotal: float


class SimulacaoOut(BaseModel):
    """Resultado da simulação de custo.

    `total_dias`/`total_diarias` são universais da missão (não somam por
    militar — dias para comissionamento não se multiplicam por pessoa).
    """

    total_geral: float
    total_dias: int
    total_diarias: float
    acrec_desloc_missao: int
    combinacoes: list[SimulacaoCombinacaoOut] = []
    pernoites: list[SimulacaoPernoiteOut] = []
