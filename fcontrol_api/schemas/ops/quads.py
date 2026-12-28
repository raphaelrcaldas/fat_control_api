from datetime import date
from typing import Annotated

from fastapi import Body
from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from fcontrol_api.schemas.funcoes import BaseFunc
from fcontrol_api.schemas.users import UserPublic


class BaseQuad(BaseModel):
    value: Annotated[date | None, Body()]
    type_id: int
    description: Annotated[str | None, Body()]


class QuadSchema(BaseQuad):
    trip_id: int


class QuadPublic(BaseQuad):
    id: int
    model_config = ConfigDict(from_attributes=True)


class QuadUpdate(BaseModel):
    id: int
    trip_id: int
    value: Annotated[date | None, Body()]
    description: Annotated[str | None, Body()]


class QuadBatchDelete(BaseModel):
    ids: list[int]


class QuadList(BaseModel):
    quads: list[QuadPublic]


class QuadsTypeSchema(BaseModel):
    id: int
    short: str
    long: str
    funcs_list: list[str]


class QuadsGroupSchema(BaseModel):
    id: int
    short: str
    long: str
    types: list[QuadsTypeSchema]


# ---------------------------------------------------------------------------
# Gerenciamento da estrutura de quadrinhos (Group -> Type -> Func)
# ---------------------------------------------------------------------------


# Em minúscula: a Escala acha o grupo pela sigla.
SiglaGrupo = Annotated[str, StringConstraints(to_lower=True)]


class QuadsGroupCreate(BaseModel):
    short: SiglaGrupo = Field(min_length=1, max_length=50)
    long: str = Field(min_length=1, max_length=150)


class QuadsGroupUpdate(BaseModel):
    short: SiglaGrupo | None = Field(default=None, min_length=1, max_length=50)
    long: str | None = Field(default=None, min_length=1, max_length=150)


class QuadsGroupOut(BaseModel):
    id: int
    short: str
    long: str
    model_config = ConfigDict(from_attributes=True)


class QuadsTypeCreate(BaseModel):
    short: str = Field(min_length=1, max_length=50)
    long: str = Field(min_length=1, max_length=150)
    funcs: list[str] = Field(default_factory=list)


class QuadsTypeUpdate(BaseModel):
    short: str | None = Field(default=None, min_length=1, max_length=50)
    long: str | None = Field(default=None, min_length=1, max_length=150)
    # Substitui o conjunto inteiro; ausente, as funções ficam como estão.
    funcs: list[str] | None = None


class QuadsTypeOut(BaseModel):
    id: int
    group_id: int
    short: str
    long: str
    funcs_list: list[str]
    model_config = ConfigDict(from_attributes=True)


class TripQuadInfo(BaseFunc):
    """Dados do tripulante no contexto de quadrinhos.

    A função (func/oper/proj/data_op) vem achatada de BaseFunc, já que é
    1:1 no próprio tripulante.
    """

    id: int
    trig: str
    user: UserPublic


class QuadOrfaoTripInfo(BaseModel):
    """Tripulante desativado no contexto de limpeza de órfãos.

    Não expõe a função: é irrelevante para a limpeza e o tripulante está
    inativo.
    """

    id: int
    trig: str
    user: UserPublic

    model_config = ConfigDict(from_attributes=True)


class TripQuadEntry(BaseModel):
    trip: TripQuadInfo
    quads: list[QuadPublic]
    quads_len: int


class QuadsOrfaoEntry(BaseModel):
    trip: QuadOrfaoTripInfo
    quads_count: int


class QuadsOrfaosDelete(BaseModel):
    tipo_quad: int
    trip_ids: list[int] = Field(min_length=1)


class QuadsOrfaosDeleteResponse(BaseModel):
    deleted: int
    trips: int


class QuadsEqualizacaoItem(BaseModel):
    """O que sai de um tripulante: primeiro os lastros, depois as datas mais
    antigas, até `ate`."""

    trip: TripQuadInfo
    total: int
    lastros: int
    datas: int
    ate: date | None


class QuadsEqualizacao(BaseModel):
    """Sem nada a sugerir, `por_tripulante` é 0 e as listas vêm vazias."""

    por_tripulante: int
    ids: list[int]
    itens: list[QuadsEqualizacaoItem]


class QuadsEqualizacaoDelete(BaseModel):
    funcao: str
    tipo_quad: int
    ids: list[int] = Field(min_length=1)
