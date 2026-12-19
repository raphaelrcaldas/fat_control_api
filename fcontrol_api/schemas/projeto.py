import re

from pydantic import BaseModel, ConfigDict, Field, field_validator

_ID_PROJETO = re.compile(r'[A-Z0-9]{2}')


def _caixa_alta(v):
    # Projeto e modelo são siglas exibidas como estão (`C8`, `KC-390`).
    return v.strip().upper() if isinstance(v, str) else v


def _id_valido(v: str) -> str:
    # O id vai na URL (`PUT/DELETE /projetos/{id}`): `/`, `?`, `#` ou `..`
    # criariam um projeto que o roteador não alcança mais.
    if not _ID_PROJETO.fullmatch(v):
        raise ValueError('O id do projeto deve ter 2 letras ou dígitos')
    return v


class ProjetoCreate(BaseModel):
    id_projeto: str
    modelo: str = Field(min_length=1, max_length=20)
    # Só na criação: `ProjetoUpdate` não tem o campo (ver o model).
    is_sim: bool = False

    _normaliza = field_validator('id_projeto', 'modelo', mode='before')(
        _caixa_alta
    )
    _valida_id = field_validator('id_projeto')(_id_valido)


class ProjetoUpdate(BaseModel):
    # O id é a PK e não se renomeia, e `is_sim` só se define na criação:
    # qualquer dos dois no corpo é 422, não um 200 que ignora o campo em
    # silêncio.
    model_config = ConfigDict(extra='forbid')

    modelo: str = Field(min_length=1, max_length=20)

    _normaliza = field_validator('modelo', mode='before')(_caixa_alta)


class ProjetoOut(BaseModel):
    id_projeto: str
    modelo: str
    is_sim: bool

    model_config = ConfigDict(from_attributes=True)


class ProjetoAdminOut(ProjetoOut):
    """Linha da listagem do catálogo: `tenants` são os `organizacao_id`
    que operam o projeto, em ordem ascendente (`[]` sem associação)."""

    tenants: list[str] = Field(default_factory=list)


class TenantProjetoCreate(BaseModel):
    projeto: str

    _normaliza = field_validator('projeto', mode='before')(_caixa_alta)
    _valida_id = field_validator('projeto')(_id_valido)
