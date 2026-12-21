from datetime import date, datetime, timezone

from pydantic import BaseModel, Field, field_validator, model_validator

# Antes disso não há etapa no FATCONTROL para o saldo se encostar.
DATA_MINIMA = date(2020, 1, 1)


class ProjetoRef(BaseModel):
    projeto: str
    modelo: str
    is_sim: bool


class HorasAntLinhaIn(BaseModel):
    projeto: str = Field(min_length=2, max_length=2)
    min_total: int = Field(ge=0, le=3_000_000)
    min_ano: int = Field(ge=0)
    ultimo_voo: date | None = None

    @model_validator(mode='after')
    def ano_cabe_no_total(self):
        if self.min_ano > self.min_total:
            raise ValueError(
                f'{self.projeto}: horas no ano maiores que o total'
            )
        return self


class HorasAntIn(BaseModel):
    """Cadastro inteiro: substitui o anterior a cada gravação."""

    data_cadastro: date
    obs: str | None = Field(default=None, max_length=500)
    linhas: list[HorasAntLinhaIn] = Field(max_length=50)

    @field_validator('obs', mode='before')
    @classmethod
    def obs_vazia_vira_none(cls, v: object) -> object:
        """Apara a `obs`; vazia ou só espaços grava NULL, não `''`."""
        if isinstance(v, str):
            return v.strip() or None
        return v

    @field_validator('data_cadastro')
    @classmethod
    def data_no_intervalo(cls, v: date) -> date:
        # Dia UTC, como a gravação de etapas.
        if v > datetime.now(timezone.utc).date():
            raise ValueError('Data de cadastro no futuro')
        if v < DATA_MINIMA:
            raise ValueError('Data de cadastro anterior a 2020')
        return v

    @model_validator(mode='after')
    def linhas_coerentes_com_a_data(self):
        vistos: set[str] = set()
        for linha in self.linhas:
            if linha.projeto in vistos:
                raise ValueError(f'Projeto {linha.projeto} repetido')
            vistos.add(linha.projeto)
            # O dia do cadastro já é das etapas.
            if linha.ultimo_voo and linha.ultimo_voo >= self.data_cadastro:
                raise ValueError(
                    f'{linha.projeto}: último voo deve ser anterior à data '
                    'de cadastro'
                )
            voo_no_ano = (
                linha.ultimo_voo is not None
                and linha.ultimo_voo.year == self.data_cadastro.year
            )
            if (linha.min_ano > 0) != voo_no_ano:
                raise ValueError(
                    f'{linha.projeto}: horas no ano exigem último voo no '
                    'ano da data de cadastro, e vice-versa'
                )
        return self


class HorasAntLinhaOut(BaseModel):
    """Sem herdar a validação da entrada: regra que aperte depois não pode
    transformar a leitura de linha antiga em 500."""

    projeto: str
    min_total: int
    min_ano: int
    ultimo_voo: date | None = None
    modelo: str
    is_sim: bool


class HorasAntOut(BaseModel):
    """Sem cadastro: `data_cadastro=None`, `obs=None` e `linhas=[]`.

    `avisos` só vem preenchido na resposta do `PUT`: projetos com etapa da
    pessoa anterior à data, em missão da organização ativa, sem linha no
    cadastro. `catalogo` é o de todos os projetos (fonte do seletor).
    """

    data_cadastro: date | None
    obs: str | None
    linhas: list[HorasAntLinhaOut]
    avisos: list[ProjetoRef]
    catalogo: list[ProjetoRef]
