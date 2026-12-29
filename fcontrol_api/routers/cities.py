from typing import Annotated

from fastapi import APIRouter, Depends
from sqlalchemy import func
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.future import select

from fcontrol_api.database import get_session
from fcontrol_api.models.shared.estados_cidades import Cidade
from fcontrol_api.schemas.cidade import CidadeSchema
from fcontrol_api.schemas.response import ApiResponse
from fcontrol_api.utils.responses import success_response
from fcontrol_api.utils.strings import escape_like

Session = Annotated[AsyncSession, Depends(get_session)]

router = APIRouter(prefix='/cities', tags=['cities'])


@router.get(
    '/',
    summary='Buscar cidades pelo nome (até 20)',
    response_model=ApiResponse[list[CidadeSchema]],
)
async def get_cities(search: str, session: Session):
    # Busca insensível a acento (unaccent): "brasilia" casa "Brasília".
    # Quem começa pelo termo vem antes: "santos" traz Santos no topo, e o
    # corte em 20 não deixa de fora a cidade procurada.
    nome = func.unaccent(Cidade.nome)
    termo = escape_like(search)
    stmt = (
        select(Cidade)
        .where(nome.ilike(func.unaccent(f'%{termo}%')))
        .order_by(
            nome.ilike(func.unaccent(f'{termo}%')).desc(),
            Cidade.nome,
            Cidade.codigo,
        )
        .limit(20)
    )
    result = await session.scalars(stmt)
    cidades = result.all()

    return success_response(
        data=[CidadeSchema.model_validate(c) for c in cidades]
    )
