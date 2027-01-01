"""Tripulantes da organização e as horas voadas de cada um."""

from typing import Annotated

from pydantic import Field

from fcontrol_api.mcp_server.acesso import contexto
from fcontrol_api.mcp_server.tools.campos import FUNCOES, Ano
from fcontrol_api.routers.estatistica.relatorio_anual import (
    get_relatorio_anual,
)
from fcontrol_api.routers.estatistica.relatorio_mensal import (
    get_relatorio_mensal,
)
from fcontrol_api.routers.ops.tripulantes import list_trips
from fcontrol_api.utils.path_ids import INTEGER_MAX

TRIPULANTES_POR_BUSCA = 50


async def buscar_tripulante(
    busca: Annotated[
        str,
        Field(
            min_length=1,
            description=(
                'Trecho do trigrama, do nome de guerra, do nome completo ou '
                'o número da identidade.'
            ),
        ),
    ],
    funcao: Annotated[str | None, Field(description=FUNCOES)] = None,
    incluir_inativos: Annotated[
        bool,
        Field(description='Traz também os inativos da organização.'),
    ] = False,
) -> list[dict]:
    """Busca tripulantes da organização; por padrão, só os ativos.

    Antes de concluir que um militar não tem cadastro, repita a busca com
    incluir_inativos verdadeiro.

    Devolve id (o trip_id das demais tools), trig (trigrama), nome_guerra,
    p_g (posto ou graduação) e func (função). No máximo 50, por
    antiguidade (ativos antes, se houver inativos): refine a busca se vier
    cheio. Com incluir_inativos, devolve também ativo (usuário e vínculo
    ativos).
    """
    async with contexto('ops.tripulantes', 'view') as ctx:
        pagina = await list_trips(
            ctx.session,
            ctx.uae,
            per_page=TRIPULANTES_POR_BUSCA,
            search=busca,
            func=funcao,
            include_inactive=incluir_inativos,
        )

        return [
            {
                'id': trip.id,
                'trig': trip.trig,
                'nome_guerra': trip.user.nome_guerra,
                'p_g': trip.user.p_g,
                'func': trip.func,
                **(
                    {'ativo': trip.active and trip.user.active}
                    if incluir_inativos
                    else {}
                ),
            }
            for trip in pagina.data
        ]


async def horas_tripulante(
    trip_id: Annotated[
        int,
        Field(
            ge=1,
            le=INTEGER_MAX,
            description='Id do tripulante (buscar_tripulante).',
        ),
    ],
    ano: Ano,
    mes: Annotated[
        int | None,
        Field(ge=1, le=12, description='Mês; sem ele, o relatório é anual.'),
    ] = None,
) -> dict:
    """Horas voadas de um tripulante, no ano ou em um mês.

    Tempos em minutos. O noturno inclui o NVG (`nvg` é parcela dele). O
    mensal traz as etapas, só desta organização: `total` é só do mês, e
    acumulado_ano e acumulado_geral vão até o fim dele (no máximo, hoje).
    Os acumulados somam só etapas registradas nesta organização, sem horas
    anteriores ao cadastro: não são o total de carreira. O anual soma as
    horas da pessoa em todas as organizações e inclui as do cadastro daquele
    ano, em sem_regime. `pousos` só conta etapas em que a pessoa foi 1P, IN
    ou AL.
    """
    async with contexto('ops.tripulantes', 'view') as ctx:
        args = (trip_id, ctx.session, ctx.uae, ctx.user)
        if mes is None:
            resposta = await get_relatorio_anual(*args, ano=ano)
        else:
            resposta = await get_relatorio_mensal(*args, ano=ano, mes=mes)

    relatorio = resposta.data.model_dump(mode='json')
    # Do militar, só o que o identifica: nada de cadastro
    relatorio['tripulante'] = resposta.data.tripulante.model_dump(
        include={'id', 'trig', 'nome_guerra', 'p_g'}
    )

    return relatorio
