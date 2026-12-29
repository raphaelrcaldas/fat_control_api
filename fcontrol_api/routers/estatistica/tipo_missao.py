from http import HTTPStatus
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from fcontrol_api.database import get_session
from fcontrol_api.models.estatistica.etapa import (
    OIEtapa,
    TipoMissao,
)
from fcontrol_api.schemas.estatistica.tipo_missao import (
    TipoMissaoCreate,
    TipoMissaoPublic,
    TipoMissaoUpdate,
)
from fcontrol_api.schemas.response import ApiResponse
from fcontrol_api.security import require_system_admin
from fcontrol_api.utils.path_ids import SMALLINT_MAX, path_id
from fcontrol_api.utils.responses import success_response

Session = Annotated[AsyncSession, Depends(get_session)]
TipoMissaoId = path_id('Tipo de missão não encontrado', maximo=SMALLINT_MAX)

# `TipoMissao` é doutrina global, sem `uae`: renomear um código reclassifica
# as etapas de todas as organizações. Leitura livre (o editor de etapa e o
# simulador precisam da lista); escrita só pelo admin de sistema.
router = APIRouter(prefix='/tipo-missao', tags=['estatistica'])


@router.get(
    '/',
    summary='Listar tipos de missão',
    status_code=HTTPStatus.OK,
    response_model=ApiResponse[list[TipoMissaoPublic]],
)
async def list_tipos_missao(session: Session):
    result = await session.scalars(select(TipoMissao).order_by(TipoMissao.cod))
    return success_response(data=list(result.all()))


@router.post(
    '/',
    summary='Criar tipo de missão',
    status_code=HTTPStatus.CREATED,
    response_model=ApiResponse[TipoMissaoPublic],
    dependencies=[Depends(require_system_admin)],
)
async def create_tipo_missao(tipo_missao: TipoMissaoCreate, session: Session):
    existing = await session.scalar(
        select(TipoMissao).where(TipoMissao.cod == tipo_missao.cod)
    )
    if existing:
        raise HTTPException(
            status_code=HTTPStatus.CONFLICT,
            detail=f'Tipo de missão com cod "{tipo_missao.cod}" já cadastrado',
        )

    new_tipo = TipoMissao(
        cod=tipo_missao.cod,
        desc=tipo_missao.desc,
    )
    session.add(new_tipo)
    await session.commit()
    await session.refresh(new_tipo)

    return success_response(
        data=TipoMissaoPublic.model_validate(new_tipo),
        message='Tipo de missão criado com sucesso',
    )


@router.put(
    '/{id}',
    summary='Atualizar tipo de missão',
    status_code=HTTPStatus.OK,
    response_model=ApiResponse[TipoMissaoPublic],
    dependencies=[Depends(require_system_admin)],
)
async def update_tipo_missao(
    id: TipoMissaoId,
    data: TipoMissaoUpdate,
    session: Session,
) -> ApiResponse[TipoMissaoPublic]:
    tipo = await session.scalar(select(TipoMissao).where(TipoMissao.id == id))
    if not tipo:
        raise HTTPException(
            status_code=HTTPStatus.NOT_FOUND,
            detail='Tipo de missão não encontrado',
        )

    updates = data.model_dump(exclude_unset=True)
    if 'cod' in updates and updates['cod'] is not None:
        existing = await session.scalar(
            select(TipoMissao).where(
                TipoMissao.cod == updates['cod'],
                TipoMissao.id != id,
            )
        )
        if existing:
            raise HTTPException(
                status_code=HTTPStatus.CONFLICT,
                detail=(
                    f'Tipo de missão com cod "{updates["cod"]}" já cadastrado'
                ),
            )

    for campo, valor in updates.items():
        setattr(tipo, campo, valor)

    await session.commit()
    await session.refresh(tipo)
    return success_response(
        data=TipoMissaoPublic.model_validate(tipo),
        message='Tipo de missão atualizado',
    )


@router.delete(
    '/{id}',
    summary='Excluir tipo de missão',
    status_code=HTTPStatus.OK,
    response_model=ApiResponse[None],
    dependencies=[Depends(require_system_admin)],
)
async def delete_tipo_missao(
    id: TipoMissaoId,
    session: Session,
) -> ApiResponse[None]:
    tipo = await session.scalar(select(TipoMissao).where(TipoMissao.id == id))
    if not tipo:
        raise HTTPException(
            status_code=HTTPStatus.NOT_FOUND,
            detail='Tipo de missão não encontrado',
        )

    in_use = await session.scalar(
        select(OIEtapa.id).where(OIEtapa.tipo_missao_id == id).limit(1)
    )
    if in_use:
        raise HTTPException(
            status_code=HTTPStatus.CONFLICT,
            detail=('Tipo de missão em uso por etapas, não pode ser removido'),
        )

    await session.delete(tipo)
    await session.commit()
    return success_response(
        message='Tipo de missão removido',
    )
