from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from fcontrol_api.enums.posto_grad import PostoGradEnum
from fcontrol_api.schemas.cegep.missoes import FragMisEmbed
from fcontrol_api.schemas.users import UserPublic


class UserFragPublic(BaseModel):
    """UserFrag para resposta pública — sem user_id e frag_id."""

    id: int
    p_g: PostoGradEnum
    sit: Literal['c', 'd', 'g']
    user: UserPublic

    model_config = ConfigDict(from_attributes=True)


class PagamentoItem(BaseModel):
    user_mis: UserFragPublic
    missao: FragMisEmbed


class TotalRepresentacao(BaseModel):
    quantidade: int = Field(description='Linhas (militar em missão) somadas')
    valor: float = Field(description='Soma em reais')


class TotalDiarias(TotalRepresentacao):
    diarias: float = Field(description='Soma das diárias; meia conta 0,5')


class TotalComissionados(BaseModel):
    quantidade: int = Field(
        description='Linhas de comissionados no filtro, que não são somadas'
    )


class TotalCustoComProblema(BaseModel):
    """Linhas de diária e gratificação com o custo em cache com problema."""

    invalidos: int = Field(description='Sem valor utilizável: entram com zero')
    desatualizados: int = Field(
        description='Entram com o valor gravado, anterior aos dados ou à '
        'fórmula atuais'
    )


class PagamentoTotais(BaseModel):
    diarias: TotalDiarias
    representacao: TotalRepresentacao = Field(
        description='Gratificação de representação'
    )
    comissionados: TotalComissionados
    custo: TotalCustoComProblema
