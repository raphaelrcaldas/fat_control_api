from datetime import date, timedelta
from http import HTTPStatus
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import and_, or_
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.future import select

from fcontrol_api.database import get_session
from fcontrol_api.models.cegep.diarias import DiariaValor, GrupoCidade, GrupoPg
from fcontrol_api.models.cegep.missoes import FragMis, PernoiteFrag, UserFrag
from fcontrol_api.models.shared.estados_cidades import Cidade
from fcontrol_api.models.shared.posto_grad import PostoGrad
from fcontrol_api.models.shared.users import User
from fcontrol_api.schemas.cegep.diaria import (
    DiariaValorCreate,
    DiariaValorPublic,
    DiariaValorUpdate,
    GrupoCidadePublic,
    GrupoPgPublic,
)
from fcontrol_api.schemas.response import ApiResponse
from fcontrol_api.security import get_current_user
from fcontrol_api.services.custos import fotografar_caches_custo
from fcontrol_api.services.missao import (
    bloquear_referencias_custo,
    mensagem_sem_referencia,
    recalcular_custos_missoes,
)
from fcontrol_api.services.vigencia import garantir_sem_sobreposicao
from fcontrol_api.utils.responses import success_response

Session = Annotated[AsyncSession, Depends(get_session)]
CurrentUser = Annotated[User, Depends(get_current_user)]

# Tabelas de valores de diária/grupos (referência financeira nacional):
# control-plane de sistema. O gate `require_system_admin` é aplicado uma
# única vez no grupo admin (routers/admin/__init__.py).
router = APIRouter(prefix='/diarias', tags=['Admin - Diárias'])


def calculate_status(data_inicio: date, data_fim: date | None) -> str:
    """Calcula status baseado nas datas"""
    today = date.today()
    if data_inicio > today:
        return 'proximo'
    if data_fim and data_fim < today:
        return 'anterior'
    return 'vigente'


@router.get(
    '/valores/',
    summary='Listar valores de diária',
    response_model=ApiResponse[list[DiariaValorPublic]],
)
async def list_diaria_valores(
    session: Session,
    grupo_cid: int | None = Query(
        None, description='Filtrar por grupo de cidade'
    ),
    grupo_pg: int | None = Query(None, description='Filtrar por grupo de P/G'),
    active_only: bool = Query(False, description='Apenas valores vigentes'),
):
    """Lista todos os valores de diárias"""
    query = select(DiariaValor)

    if grupo_cid is not None:
        query = query.where(DiariaValor.grupo_cid == grupo_cid)

    if grupo_pg is not None:
        query = query.where(DiariaValor.grupo_pg == grupo_pg)

    if active_only:
        today = date.today()
        query = query.where(
            and_(
                DiariaValor.data_inicio <= today,
                or_(
                    DiariaValor.data_fim.is_(None),
                    DiariaValor.data_fim >= today,
                ),
            )
        )

    query = query.order_by(
        DiariaValor.grupo_cid,
        DiariaValor.grupo_pg,
        DiariaValor.data_inicio.desc(),
    )

    result = await session.scalars(query)
    valores = result.all()

    # Adiciona status calculado
    return success_response(
        data=[
            DiariaValorPublic(
                id=v.id,
                grupo_pg=v.grupo_pg,
                grupo_cid=v.grupo_cid,
                valor=v.valor,
                data_inicio=v.data_inicio,
                data_fim=v.data_fim,
                status=calculate_status(v.data_inicio, v.data_fim),
            )
            for v in valores
        ]
    )


@router.get(
    '/valores/{valor_id}',
    summary='Obter valor de diária',
    response_model=ApiResponse[DiariaValorPublic],
)
async def get_diaria_valor(valor_id: int, session: Session):
    """Busca valor de diária por ID"""
    valor = await session.scalar(
        select(DiariaValor).where(DiariaValor.id == valor_id)
    )

    if not valor:
        raise HTTPException(
            status_code=HTTPStatus.NOT_FOUND,
            detail='Valor de diária não encontrado',
        )

    return success_response(
        data=DiariaValorPublic(
            id=valor.id,
            grupo_pg=valor.grupo_pg,
            grupo_cid=valor.grupo_cid,
            valor=valor.valor,
            data_inicio=valor.data_inicio,
            data_fim=valor.data_fim,
            status=calculate_status(valor.data_inicio, valor.data_fim),
        )
    )


@router.post(
    '/valores/',
    summary='Criar valor de diária',
    status_code=HTTPStatus.CREATED,
    response_model=ApiResponse[DiariaValorPublic],
)
async def create_diaria_valor(
    data: DiariaValorCreate, session: Session, current_user: CurrentUser
):
    """Cria um novo valor de diária"""
    await bloquear_referencias_custo(session, exclusiva=True)
    if data.data_fim and data.data_fim <= data.data_inicio:
        raise HTTPException(
            status_code=HTTPStatus.BAD_REQUEST,
            detail='Data fim deve ser maior que data início',
        )

    # Auto-fechar periodo anterior ativo (mesmo grupo_pg + grupo_cid)
    anterior = await session.scalar(
        select(DiariaValor).where(
            and_(
                DiariaValor.grupo_pg == data.grupo_pg,
                DiariaValor.grupo_cid == data.grupo_cid,
                DiariaValor.data_fim.is_(None),
            )
        )
    )

    referencias_antes = await fotografar_caches_custo(session)

    if anterior:
        nova_data_fim = data.data_inicio - timedelta(days=1)
        # A vigência anterior precisa terminar depois de começar (a tabela
        # exige `data_inicio < data_fim`): começar no dia seguinte ao início
        # dela também é recusado, em vez de estourar a restrição (500).
        if nova_data_fim <= anterior.data_inicio:
            raise HTTPException(
                status_code=HTTPStatus.BAD_REQUEST,
                detail=(
                    'O novo valor precisa começar pelo menos dois dias '
                    'depois do início do valor vigente '
                    f'({anterior.data_inicio.strftime("%d/%m/%Y")})'
                ),
            )
        anterior.data_fim = nova_data_fim

    # Rede de seguranca contra faixas sobrepostas para a mesma chave
    # (grupo_pg + grupo_cid); o auto-close acima fechou o periodo aberto,
    # aqui barramos qualquer outra faixa que ainda conflite.
    await garantir_sem_sobreposicao(
        session,
        DiariaValor,
        [
            DiariaValor.grupo_pg == data.grupo_pg,
            DiariaValor.grupo_cid == data.grupo_cid,
        ],
        data.data_inicio,
        data.data_fim,
    )

    new_valor = DiariaValor(
        grupo_pg=data.grupo_pg,
        grupo_cid=data.grupo_cid,
        valor=data.valor,
        data_inicio=data.data_inicio,
        data_fim=data.data_fim,
    )

    session.add(new_valor)
    await session.flush()

    # Autoencerrar a referência aberta altera também as datas posteriores
    # ao fim da nova vigência; o recálculo deve manter esse extremo aberto.
    resultado = await recalcular_custos_missoes(
        data.data_inicio,
        None if anterior else data.data_fim,
        session,
        user_id=current_user.id,
        referencias_antes=referencias_antes,
    )

    await session.commit()
    await session.refresh(new_valor)

    return success_response(
        data=DiariaValorPublic(
            id=new_valor.id,
            grupo_pg=new_valor.grupo_pg,
            grupo_cid=new_valor.grupo_cid,
            valor=new_valor.valor,
            data_inicio=new_valor.data_inicio,
            data_fim=new_valor.data_fim,
            status=calculate_status(new_valor.data_inicio, new_valor.data_fim),
        ),
        message=(
            'Valor de diária criado com sucesso'
            + mensagem_sem_referencia(resultado)
        ),
    )


@router.put(
    '/valores/{valor_id}',
    summary='Atualizar valor de diária',
    response_model=ApiResponse[DiariaValorPublic],
)
async def update_diaria_valor(
    valor_id: int,
    data: DiariaValorUpdate,
    session: Session,
    current_user: CurrentUser,
):
    """Atualiza um valor de diária existente"""
    await bloquear_referencias_custo(session, exclusiva=True)
    db_valor = await session.scalar(
        select(DiariaValor).where(DiariaValor.id == valor_id)
    )

    if not db_valor:
        raise HTTPException(
            status_code=HTTPStatus.NOT_FOUND,
            detail='Valor de diária não encontrado',
        )

    # Guardar datas originais para recalculo
    old_inicio = db_valor.data_inicio
    old_fim = db_valor.data_fim

    update_data = data.model_dump(exclude_unset=True)

    # Valida datas
    data_inicio = update_data.get('data_inicio', db_valor.data_inicio)
    data_fim = update_data.get('data_fim', db_valor.data_fim)
    if data_fim and data_fim <= data_inicio:
        raise HTTPException(
            status_code=HTTPStatus.BAD_REQUEST,
            detail='Data fim deve ser maior que data início',
        )

    # So checamos sobreposicao quando as datas mudam; o schema de update nao
    # permite alterar grupo_pg/grupo_cid, e editar apenas `valor` nao desloca
    # o periodo (nao pode criar conflito novo).
    if {'data_inicio', 'data_fim'} & update_data.keys():
        await garantir_sem_sobreposicao(
            session,
            DiariaValor,
            [
                DiariaValor.grupo_pg == db_valor.grupo_pg,
                DiariaValor.grupo_cid == db_valor.grupo_cid,
            ],
            data_inicio,
            data_fim,
            excluir_id=valor_id,
        )

    referencias_antes = await fotografar_caches_custo(session)

    for key, value in update_data.items():
        setattr(db_valor, key, value)

    await session.flush()

    # Recalcular com uniao dos periodos (antigo + novo)
    inicio_min = min(old_inicio, data_inicio)
    fim_max = (
        None if old_fim is None or data_fim is None else max(old_fim, data_fim)
    )

    resultado = await recalcular_custos_missoes(
        inicio_min,
        fim_max,
        session,
        user_id=current_user.id,
        referencias_antes=referencias_antes,
    )

    await session.commit()
    await session.refresh(db_valor)

    return success_response(
        data=DiariaValorPublic(
            id=db_valor.id,
            grupo_pg=db_valor.grupo_pg,
            grupo_cid=db_valor.grupo_cid,
            valor=db_valor.valor,
            data_inicio=db_valor.data_inicio,
            data_fim=db_valor.data_fim,
            status=calculate_status(db_valor.data_inicio, db_valor.data_fim),
        ),
        message=(
            'Valor de diária atualizado com sucesso'
            + mensagem_sem_referencia(resultado)
        ),
    )


@router.delete(
    '/valores/{valor_id}',
    summary='Excluir valor de diária',
    response_model=ApiResponse[None],
)
async def delete_diaria_valor(
    valor_id: int, session: Session, current_user: CurrentUser
):
    """Deleta um valor de diária"""
    await bloquear_referencias_custo(session, exclusiva=True)
    db_valor = await session.scalar(
        select(DiariaValor).where(DiariaValor.id == valor_id)
    )

    if not db_valor:
        raise HTTPException(
            status_code=HTTPStatus.NOT_FOUND,
            detail='Valor de diária não encontrado',
        )

    # Verificar se ha missoes com UserFrag sit='c' ou 'd' no periodo
    query_check = (
        select(UserFrag.id)
        .join(FragMis, FragMis.id == UserFrag.frag_id)
        .join(PernoiteFrag, PernoiteFrag.frag_id == FragMis.id)
        .where(
            UserFrag.sit.in_(['c', 'd']),
            PernoiteFrag.data_fim >= db_valor.data_inicio,
        )
    )
    if db_valor.data_fim is not None:
        query_check = query_check.where(
            PernoiteFrag.data_ini <= db_valor.data_fim
        )

    missao_vinculada = await session.scalar(query_check.limit(1))
    if missao_vinculada:
        raise HTTPException(
            status_code=HTTPStatus.CONFLICT,
            detail=(
                'Não é possível deletar: existem missões com '
                'diárias no período deste valor'
            ),
        )

    # Guardar datas antes de deletar
    del_inicio = db_valor.data_inicio
    del_fim = db_valor.data_fim

    referencias_antes = await fotografar_caches_custo(session)

    await session.delete(db_valor)
    await session.flush()

    resultado = await recalcular_custos_missoes(
        del_inicio,
        del_fim,
        session,
        user_id=current_user.id,
        referencias_antes=referencias_antes,
    )

    await session.commit()

    return success_response(
        message=(
            'Valor de diária deletado com sucesso'
            + mensagem_sem_referencia(resultado)
        )
    )


@router.get(
    '/grupos-cidade/',
    summary='Listar grupos de cidade para diárias',
    response_model=ApiResponse[list[GrupoCidadePublic]],
)
async def list_grupos_cidade(session: Session):
    """Lista todos os grupos de cidade com cidades associadas"""
    query = (
        select(GrupoCidade, Cidade)
        .join(Cidade, GrupoCidade.cidade_id == Cidade.codigo)
        .order_by(GrupoCidade.grupo, Cidade.nome)
    )

    result = await session.execute(query)
    rows = result.all()

    return success_response(
        data=[
            GrupoCidadePublic(
                id=gc.id,
                grupo=gc.grupo,
                cidade_id=gc.cidade_id,
                cidade={
                    'codigo': cidade.codigo,
                    'nome': cidade.nome,
                    'uf': cidade.uf,
                }
                if cidade
                else None,
            )
            for gc, cidade in rows
        ]
    )


@router.get(
    '/grupos-pg/',
    summary='Listar grupos de posto/graduação para diárias',
    response_model=ApiResponse[list[GrupoPgPublic]],
)
async def list_grupos_pg(session: Session):
    """Lista todos os grupos de posto/graduação"""
    query = (
        select(GrupoPg, PostoGrad)
        .join(PostoGrad, GrupoPg.pg_short == PostoGrad.short)
        .order_by(GrupoPg.grupo, PostoGrad.ant)
    )

    result = await session.execute(query)
    rows = result.all()

    return success_response(
        data=[
            GrupoPgPublic(
                id=gpg.id,
                grupo=gpg.grupo,
                pg_short=gpg.pg_short,
                pg_mid=pg.mid if pg else None,
                pg_long=pg.long if pg else None,
                circulo=pg.circulo if pg else None,
            )
            for gpg, pg in rows
        ]
    )
