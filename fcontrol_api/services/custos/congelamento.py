"""Congelamento de missões por comissionamento fechado.

Uma missão está congelada quando algum militar `c` dela pertence a um
comissionamento `fechado` da mesma UAE cuja janela a contém. A fronteira
de data é a mesma de `services.comis.filtro_missoes_periodo`: compara
`date(afast)` e `date(regres)`, com `data_ab` e `data_fc` inclusivos.
"""

from collections import defaultdict

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from fcontrol_api.models.cegep.comiss import Comissionamento
from fcontrol_api.models.cegep.missoes import FragMis, UserFrag


async def missoes_congeladas(
    missao_ids: list[int], session: AsyncSession
) -> dict[int, list[int]]:
    """`{missao_id: [ids dos comissionamentos fechados]}`.

    Mapa vazio quando nenhuma das missões está congelada.
    """
    if not missao_ids:
        return {}

    linhas = await session.execute(
        select(FragMis.id, Comissionamento.id)
        .select_from(UserFrag)
        .join(FragMis, FragMis.id == UserFrag.frag_id)
        .join(
            Comissionamento,
            (Comissionamento.user_id == UserFrag.user_id)
            & (Comissionamento.uae == FragMis.uae)
            & (Comissionamento.status == 'fechado')
            & (Comissionamento.data_ab <= func.date(FragMis.afast))
            & (Comissionamento.data_fc >= func.date(FragMis.regres)),
        )
        .where(UserFrag.sit == 'c', FragMis.id.in_(missao_ids))
        .order_by(FragMis.id, Comissionamento.id)
    )
    congeladas: dict[int, list[int]] = defaultdict(list)
    for missao_id, comiss_id in linhas:
        if comiss_id not in congeladas[missao_id]:
            congeladas[missao_id].append(comiss_id)
    return dict(congeladas)
