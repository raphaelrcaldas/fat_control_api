"""Posto do militar na missão, obtido do histórico de promoções.

Única definição da regra: a consulta da tela e a gravação passam por aqui.
"""

from collections.abc import Mapping
from datetime import date, datetime, timedelta
from http import HTTPStatus

from fastapi import HTTPException
from sqlalchemy import or_
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.future import select

from fcontrol_api.enums.posto_grad import PostoGradEnum
from fcontrol_api.models.cegep.missoes import FragMis, UserFrag
from fcontrol_api.models.shared.users import User, UserPromo
from fcontrol_api.schemas.cegep.missoes import (
    FragMisSchema,
    PostoMissaoOut,
    PostosMissaoInput,
)

ATUALIZE = 'Atualize o histórico de promoções do militar.'
MILITAR_NAO_ENCONTRADO = 'Militar não encontrado nesta unidade.'


def termina_com_meia_diaria(payload: FragMisSchema) -> bool:
    regres = payload.regres.date()
    return any(
        p.meia_diaria and p.data_fim == regres for p in payload.pernoites
    )


def _br(data: date) -> str:
    return data.strftime('%d/%m/%Y')


def _resolver(
    user_id: int,
    sit: str | None,
    promos: list[tuple[date, PostoGradEnum]],
    gravado: PostoGradEnum | None,
    afast: date,
    regres: date,
    regresso_pago: bool,
) -> PostoMissaoOut:
    """`promos` em ordem de data. `gravado` é o posto que a missão já tem para
    este militar; None quando ele está sendo incluído."""
    do_historico = next(
        (p_g for data, p_g in reversed(promos) if data <= afast), None
    )
    # `c/d` não recebe a data do regresso, salvo com meia diária nela; `g`
    # recebe todas. Promoção em data não paga não muda o valor da missão.
    ultima_paga = (
        regres if sit == 'g' or regresso_pago else regres - timedelta(days=1)
    )
    troca = next(
        ((data, novo) for data, novo in promos if afast < data <= ultima_paga),
        None,
    )
    # Promoção no período sem o posto anterior a ela: o gravado não serve, que
    # valeria para a missão inteira.
    p_g = do_historico or (None if troca else gravado)
    if p_g is None:
        return PostoMissaoOut(
            user_id=user_id,
            bloqueia=True,
            atualizar_historico=True,
            aviso=(
                'Posto não calculado: não há promoção registrada no '
                f'histórico até {_br(afast)}. {ATUALIZE}'
            ),
        )

    if troca:
        data, novo = troca
        # Em `g` a data do regresso é paga: a 1ª missão termina na véspera,
        # senão o dia da promoção seria pago nas duas.
        fim, complemento, horario = (
            (data - timedelta(days=1), '', '')
            if sit == 'g'
            else (
                data,
                ', sem meia diária',
                ', sem começar antes do horário de regresso da primeira',
            )
        )
        return PostoMissaoOut(
            user_id=user_id,
            p_g=p_g,
            bloqueia=True,
            aviso=(
                'Pelo histórico de promoções, há promoção a '
                f'{novo.value.upper()} em {_br(data)}, durante a missão. '
                f'Lance duas missões: de {_br(afast)} a {_br(fim)}'
                f'{complemento}, como {p_g.value.upper()}; e a partir de '
                f'{_br(data)}, como {novo.value.upper()}'
                f'{horario}.'
            ),
        )

    aviso = None
    if do_historico is None:
        aviso = (
            'Posto não calculado: não há promoção registrada no histórico '
            f'até {_br(afast)}. Mantido o já gravado na missão: '
            f'{p_g.value.upper()}. {ATUALIZE}'
        )
    elif gravado and gravado != do_historico:
        aviso = (
            f'A missão foi gravada com {gravado.value.upper()}, mas o '
            f'histórico de promoções indica {p_g.value.upper()} em '
            f'{_br(afast)}. Ao salvar, o posto será corrigido e o valor da '
            'missão pode mudar. Antes, confira se não falta promoção no '
            'histórico.'
        )
    return PostoMissaoOut(
        user_id=user_id,
        p_g=p_g,
        aviso=aviso,
        # Aviso aqui sempre aponta para o histórico: sem registro até a data
        # ou, com promoção faltando no meio, posto diferente do gravado.
        atualizar_historico=aviso is not None,
    )


def _conferir_cadastro(
    posto: PostoMissaoOut,
    promos: list[tuple[date, PostoGradEnum]],
    atual: PostoGradEnum,
) -> None:
    """Última promoção diferente do posto atual: falta registro no histórico,
    e o posto calculado pode estar errado. Avisa, sem impedir."""
    if not promos or promos[-1][1] == atual:
        return
    aviso = (
        f'A última promoção do histórico ({promos[-1][1].value.upper()}) é '
        f'diferente do posto atual do cadastro ({atual.value.upper()}), e o '
        'posto calculado pode estar incorreto.'
    )
    if ATUALIZE not in (posto.aviso or ''):
        aviso = f'{aviso} {ATUALIZE}'
    posto.aviso = f'{posto.aviso} {aviso}' if posto.aviso else aviso
    posto.atualizar_historico = True


async def _resolver_postos(
    militares: Mapping[int, str | None],
    gravados: Mapping[int, PostoGradEnum],
    afast: datetime,
    regres: datetime,
    regresso_pago: bool,
    session: AsyncSession,
    active_org: str,
) -> list[PostoMissaoOut]:
    """Só militar da org ativa, ou que já está na missão (transferido depois
    dela): o histórico dos demais não sai nem em mensagem de erro."""
    linhas = await session.execute(
        select(UserPromo.user_id, UserPromo.data_promo, UserPromo.p_g)
        .where(UserPromo.user_id.in_(militares))
        .order_by(UserPromo.data_promo)
    )
    promos: dict[int, list[tuple[date, PostoGradEnum]]] = {}
    for user_id, data, p_g in linhas:
        promos.setdefault(user_id, []).append((data, PostoGradEnum(p_g)))

    linhas = await session.execute(
        select(User.id, User.p_g).where(
            User.id.in_(militares),
            or_(User.unidade == active_org, User.id.in_(gravados)),
        )
    )
    atuais = {user_id: PostoGradEnum(p_g) for user_id, p_g in linhas}

    postos: list[PostoMissaoOut] = []
    for user_id, sit in militares.items():
        if user_id not in atuais:
            postos.append(
                PostoMissaoOut(
                    user_id=user_id,
                    bloqueia=True,
                    aviso=MILITAR_NAO_ENCONTRADO,
                )
            )
            continue
        historico = promos.get(user_id, [])
        posto = _resolver(
            user_id,
            sit,
            historico,
            gravados.get(user_id),
            afast.date(),
            regres.date(),
            regresso_pago,
        )
        _conferir_cadastro(posto, historico, atuais[user_id])
        postos.append(posto)
    return postos


async def consultar_postos(
    payload: PostosMissaoInput, session: AsyncSession, active_org: str
) -> list[PostoMissaoOut]:
    """Posto de cada militar no período, sem gravar nada."""
    gravados: dict[int, PostoGradEnum] = {}
    if payload.missao_id:
        linhas = await session.execute(
            select(UserFrag.user_id, UserFrag.p_g)
            .join(FragMis, FragMis.id == UserFrag.frag_id)
            .where(FragMis.id == payload.missao_id, FragMis.uae == active_org)
        )
        gravados = {uid: PostoGradEnum(p_g) for uid, p_g in linhas}

    return await _resolver_postos(
        {m.user_id: m.sit for m in payload.militares},
        gravados,
        payload.afast,
        payload.regres,
        payload.meia_diaria_regresso,
        session,
        active_org,
    )


async def aplicar_postos(
    payload: FragMisSchema,
    gravados: Mapping[int, PostoGradEnum],
    session: AsyncSession,
    active_org: str,
) -> None:
    """Troca o `p_g` recebido pelo do histórico; 400 com todos os motivos
    quando algum militar não pode ser lançado no período."""
    postos = await _resolver_postos(
        {u.user_id: u.sit for u in payload.users},
        gravados,
        payload.afast,
        payload.regres,
        termina_com_meia_diaria(payload),
        session,
        active_org,
    )

    erros: list[str] = []
    for militar, posto in zip(payload.users, postos, strict=True):
        if posto.p_g and not posto.bloqueia:
            militar.p_g = posto.p_g
            continue
        nome = militar.user.nome_guerra.upper()
        erros.append(f'- {nome}: {posto.aviso}')
    if erros:
        raise HTTPException(
            status_code=HTTPStatus.BAD_REQUEST,
            detail='Corrija os seguintes itens:\n' + '\n'.join(erros),
        )
