from datetime import date

from pydantic import BaseModel, Field


class MetricasAnuais(BaseModel):
    """Tempos em minutos. O noturno inclui o NVG; `nvg` é parcela dele."""

    tvoo: int = 0
    diurno: int = 0
    noturno: int = 0
    nvg: int = 0
    sem_regime: int = 0
    pousos: int = Field(
        default=0,
        description=(
            'Pousos creditados à pessoa: soma dos pousos das etapas em que '
            'ela ocupou 1P, IN ou AL; as demais somam 0.'
        ),
    )
    etapas: int = 0
    ultimo_voo: date | None = None


class FuncaoAnual(MetricasAnuais):
    func: str
    nome: str


class AeronaveFuncaoAnual(FuncaoAnual):
    modelo: str


class ResumoAnual(BaseModel):
    total: MetricasAnuais = Field(default_factory=MetricasAnuais)
    por_funcao: list[FuncaoAnual] = Field(default_factory=list)
    por_aeronave_funcao: list[AeronaveFuncaoAnual] = Field(
        default_factory=list
    )


class TripulanteRelatorio(BaseModel):
    """Identificacao sem funcao de cadastro ou operacionalidade."""

    id: int
    user_id: int
    p_g: str
    nome_guerra: str
    nome_completo: str | None = None
    trig: str


class ProjetoAnual(BaseModel):
    """Totais do ano num projeto: horas no ano do cadastro + etapas.

    As horas no ano do cadastro não têm regime: entram em `tvoo` e
    `sem_regime`. Só agregados, inclusive de outras organizações.

    `horas_cadastro` são os minutos do projeto que vêm do cadastro de horas
    anteriores; já estão incluídos em `tvoo` e em `sem_regime`.
    """

    projeto: str
    modelo: str
    is_sim: bool
    tvoo: int = 0
    diurno: int = 0
    noturno: int = 0
    nvg: int = 0
    sem_regime: int = 0
    horas_cadastro: int = 0
    ultimo_voo: date | None = None


class RelatorioAnual(BaseModel):
    """Quadros e totais por projeto somam todas as organizações da pessoa.

    `data_cadastro` é a do cadastro de horas anteriores, de qualquer ano
    (`None` sem cadastro): as horas no ano dele só entram quando
    `data_cadastro.year == ano`. Em ano anterior ao do cadastro,
    `por_projeto` é `None` e `por_projeto_motivo` diz por quê.
    """

    ano: int
    tripulante: TripulanteRelatorio
    aeronaves: ResumoAnual
    simuladores: ResumoAnual
    por_projeto: list[ProjetoAnual] | None
    por_projeto_motivo: str | None = None
    data_cadastro: date | None = None
