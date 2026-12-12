from datetime import date
from http import HTTPStatus
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import func as sql_func
from sqlalchemy import or_, select, text, true
from sqlalchemy.ext.asyncio import AsyncSession

from fcontrol_api.database import get_session
from fcontrol_api.models.aeromedica.cartoes import CartaoSaude
from fcontrol_api.models.estatistica.etapa import Etapa, Missao, TripEtapa
from fcontrol_api.models.instrucao.cartoes import Cartao
from fcontrol_api.models.inteligencia.passaportes import Passaporte
from fcontrol_api.models.seg_voo.crm import CrmCertificado
from fcontrol_api.models.shared.funcoes import FuncaoPosicao
from fcontrol_api.models.shared.tripulantes import Tripulante
from fcontrol_api.models.shared.users import User
from fcontrol_api.schemas.estatistica.sebo import (
    SeboCartoes,
    SeboTripOut,
    SeboVoo,
)
from fcontrol_api.schemas.response import ApiResponse
from fcontrol_api.security import ActiveOrg
from fcontrol_api.services.restricoes import (
    POSICOES_ISENTAS_DESADAPTACAO,
    elegivel_desadaptacao,
)
from fcontrol_api.utils.responses import success_response

Session = Annotated[AsyncSession, Depends(get_session)]

router = APIRouter(prefix='/sebo', tags=['estatistica'])

Oper = Literal['in', 'op', 'ba', 'al']

# Piloto que voou como OE-3 não soma no Pau de Sebo de piloto: a posição só
# entra quando pedida explicitamente (`pos=O3`).
POSICOES_FORA_POR_PADRAO = {'pil': frozenset({'O3'})}


async def _posicoes_da_funcao(
    session: AsyncSession, func: str, pos: list[str] | None
) -> list[str] | None:
    """Posições a bordo que somam horas, derivadas do catálogo da função.

    Sem `pos`, todas as da função, menos as fora por padrão. Com
    `pos`, só as pedidas, que precisam ser da função (422). Função sem
    posições no catálogo (esporádica) não recorta etapas: devolve None.
    """
    catalogo = list(
        await session.scalars(
            select(FuncaoPosicao.cod).where(FuncaoPosicao.func_cod == func)
        )
    )
    if pos:
        alheias = sorted(set(pos) - set(catalogo))
        if alheias:
            raise HTTPException(
                status_code=HTTPStatus.UNPROCESSABLE_ENTITY,
                detail=(
                    f'Posição fora da função {func}: {", ".join(alheias)}'
                ),
            )
        return pos
    fora = POSICOES_FORA_POR_PADRAO.get(func, frozenset())
    return [cod for cod in catalogo if cod not in fora] or None


@router.get(
    '/',
    status_code=HTTPStatus.OK,
    response_model=ApiResponse[list[SeboTripOut]],
)
async def list_sebo(
    session: Session,
    active_org: ActiveOrg,
    func: Annotated[str, Query()],
    oper: Annotated[list[Oper] | None, Query()] = None,
    pos: Annotated[list[str] | None, Query()] = None,
    ano: Annotated[int | None, Query(ge=2020)] = None,
) -> ApiResponse[list[SeboTripOut]]:
    """Dados agregados do Pau de Sebo por tripulante.

    As horas somam só as etapas voadas nas posições a bordo da função
    (catálogo `funcoes_posicoes`); `pos` recorta essas posições e
    `oper` filtra os tripulantes pela operacionalidade. No ano corrente
    entram os tripulantes ativos, com ou sem voo, e os inativos com horas
    reais no ano; num ano anterior, só quem tem horas reais naquele ano.
    Voar no ano usa as mesmas posições das horas; `active` distingue os
    inativos.

    DSV e cartões são estado atual e só vêm no ano corrente (ou num ano
    futuro, que não tem horas). Num ano anterior, `data_ult_voo` é o
    último voo real dentro daquele ano, e `dsv` e os cartões vêm vazios.
    `elegivel_desadaptacao` diz se o DSV do tripulante vira alerta.
    """
    func_bordo_list = await _posicoes_da_funcao(session, func, pos)
    recorte_sem_desadaptacao = bool(pos) and set(pos) <= (
        POSICOES_ISENTAS_DESADAPTACAO
    )
    ref_ano = ano or date.today().year
    jan1 = date(ref_ano, 1, 1)
    dec31 = date(ref_ano, 12, 31)

    # Ranking de horas voadas reais: simulador é o que a missão diz ser,
    # não a linha de esforço imputada — sessão sem OI também fica fora.
    nao_sim = Missao.is_simulador.is_(False)
    no_ano = (Etapa.data >= jan1) & (Etapa.data <= dec31) & nao_sim

    soma_ano = sql_func.sum(Etapa.tvoo).filter(no_ano)
    h_ano = sql_func.coalesce(soma_ano, 0).label('h_ano')

    # DSV é estado atual, como a validade dos cartões: no ano corrente
    # conta o último voo real e ignora o `ano` (etapa futura não existe:
    # o cadastro recusa). Num ano anterior, DSV e validade de hoje não
    # descrevem aquele ano: fica só o último voo dentro dele.
    passado = ref_ano < date.today().year
    hoje = sql_func.current_date()
    ult_voo = sql_func.max(Etapa.data).filter(no_ano if passado else nao_sim)
    dsv = (hoje - ult_voo).label('dsv')
    data_ult_voo = ult_voo.label('data_ult_voo')

    query = (
        select(
            Tripulante.id.label('trip_id'),
            User.p_g,
            User.nome_guerra,
            Tripulante.trig,
            Tripulante.func,
            Tripulante.oper,
            Tripulante.active,
            h_ano,
            dsv,
            data_ult_voo,
            CartaoSaude.cemal.label('cartao_cemal'),
            CartaoSaude.tovn.label('cartao_tovn'),
            CartaoSaude.imae.label('cartao_imae'),
            CrmCertificado.data_validade.label('cartao_crm'),
            Passaporte.validade_passaporte.label('cartao_val_pass'),
            Passaporte.validade_visa.label('cartao_val_visa'),
            Cartao.cvi_validade.label('cartao_cvi'),
            Cartao.ptai_validade.label('cartao_ptai'),
        )
        .select_from(Tripulante)
        .join(User, User.id == Tripulante.user_id)
        .outerjoin(
            CartaoSaude,
            CartaoSaude.user_id == User.id,
        )
        .outerjoin(
            CrmCertificado,
            CrmCertificado.user_id == User.id,
        )
        .outerjoin(
            Passaporte,
            Passaporte.user_id == User.id,
        )
        .outerjoin(
            Cartao,
            Cartao.user_id == User.id,
        )
        .outerjoin(
            TripEtapa,
            (TripEtapa.trip_id == Tripulante.id)
            & (
                TripEtapa.func_bordo.in_(func_bordo_list)
                if func_bordo_list
                else true()
            ),
        )
        .outerjoin(
            Etapa,
            Etapa.id == TripEtapa.etapa_id,
        )
        .outerjoin(
            Missao,
            Missao.id == Etapa.missao_id,
        )
        .where(
            Tripulante.uae == active_org,
            Tripulante.func == func,
        )
        .group_by(
            Tripulante.id,
            User.p_g,
            User.nome_guerra,
            Tripulante.trig,
            Tripulante.func,
            Tripulante.oper,
            CartaoSaude.cemal,
            CartaoSaude.tovn,
            CartaoSaude.imae,
            CrmCertificado.data_validade,
            Passaporte.validade_passaporte,
            Passaporte.validade_visa,
            Cartao.cvi_validade,
            Cartao.ptai_validade,
        )
        # Voar no ano usa a mesma regra das horas. No ano corrente o ativo
        # sem voo fica (recém-chegado, afastado) e o inativo só se voou.
        # Num ano anterior só quem voou nele: o tripulante que chegou
        # depois não tem relação com aquele ano, e não há histórico de
        # quem estava na unidade.
        .having(
            soma_ano > 0
            if passado
            else or_(Tripulante.active.is_(True), soma_ano > 0)
        )
        .order_by(
            text('h_ano DESC'),
            Tripulante.id,
        )
    )

    if oper:
        query = query.where(Tripulante.oper.in_(oper))

    rows = await session.execute(query)
    items = [
        SeboTripOut(
            trip_id=r.trip_id,
            p_g=r.p_g,
            nome_guerra=r.nome_guerra,
            trig=r.trig,
            func=r.func,
            oper=r.oper,
            active=r.active,
            elegivel_desadaptacao=not recorte_sem_desadaptacao
            and elegivel_desadaptacao(funcao=r.func, operacionalidade=r.oper),
            voo=SeboVoo(
                h_ano=r.h_ano,
                dsv=None if passado else r.dsv,
                data_ult_voo=r.data_ult_voo,
            ),
            cartoes=SeboCartoes()
            if passado
            else SeboCartoes(
                cemal=r.cartao_cemal,
                tovn=r.cartao_tovn,
                imae=r.cartao_imae,
                crm=r.cartao_crm,
                val_pass=r.cartao_val_pass,
                val_visa=r.cartao_val_visa,
                cvi=r.cartao_cvi,
                ptai=r.cartao_ptai,
            ),
        )
        for r in rows.all()
    ]

    return success_response(data=items)
