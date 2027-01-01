"""Etapas voadas e tipos de missão."""

from datetime import date
from typing import Annotated, Literal

from fastmcp.exceptions import ToolError
from pydantic import Field

from fcontrol_api.mcp_server.acesso import contexto
from fcontrol_api.mcp_server.tools.campos import FUNCOES
from fcontrol_api.routers.estatistica.etapas import list_etapas
from fcontrol_api.routers.estatistica.tipo_missao import list_tipos_missao
from fcontrol_api.schemas.estatistica.etapa import (
    EtapaOut,
    MissaoComEtapasOut,
)
from fcontrol_api.schemas.estatistica.tipo_missao import TipoMissaoPublic
from fcontrol_api.utils.path_ids import SMALLINT_MAX

PERIODO_MAXIMO_DIAS = 366
ETAPAS_POR_BUSCA = 50

# Campos de cada etapa devolvidos por `buscar_etapas`: do tripulante, só o
# necessário para identificá-lo e saber a função exercida.
_CAMPOS_MISSAO = {
    'id': True,
    'titulo': True,
    'obs': True,
    'etapas': {
        '__all__': {
            **dict.fromkeys(EtapaOut.model_fields, True),
            'tripulantes': {
                '__all__': {
                    'trip_id',
                    'trig',
                    'nome_guerra',
                    'p_g',
                    'func',
                    'func_bordo',
                }
            },
        }
    },
}


def _sem_brancos(missao: MissaoComEtapasOut) -> dict:
    """Missão e etapas sem os nulos e as listas vazias, para caber menos.

    Zero e `False` são valores lançados e permanecem.
    """
    dados = missao.model_dump(
        mode='json', include=_CAMPOS_MISSAO, exclude_none=True
    )
    dados['etapas'] = [
        {campo: valor for campo, valor in etapa.items() if valor != []}
        for etapa in dados['etapas']
    ]

    return dados


async def listar_tipos_missao() -> list[dict]:
    """Tipos de missão usados nas OIs (Ordens de Instrução).

    Devolve id, cod (código de 2 dígitos e 2 letras) e desc (descrição).
    """
    async with contexto('estatistica.etapas', 'view') as ctx:
        tipos = (await list_tipos_missao(ctx.session)).data

        return [TipoMissaoPublic.model_validate(t).model_dump() for t in tipos]


async def buscar_etapas(
    data_ini: Annotated[
        date, Field(description='Primeiro dia (Zulu), AAAA-MM-DD.')
    ],
    data_fim: Annotated[
        date,
        Field(
            description=(
                'Último dia (Zulu), AAAA-MM-DD. O período tem no máximo '
                '366 dias, contando os dois extremos.'
            )
        ),
    ],
    aeronave: Annotated[
        str | None,
        Field(max_length=4, description='Matrícula exata da aeronave.'),
    ] = None,
    tripulante: Annotated[
        str | None,
        Field(description='Trecho do trigrama ou do nome de guerra.'),
    ] = None,
    funcao: Annotated[
        str | None,
        Field(
            max_length=3,
            description=(
                f'{FUNCOES} Junto com `tripulante`, vale para a função que '
                'ele exerceu na etapa.'
            ),
        ),
    ] = None,
    esf_aer_id: Annotated[
        int | None,
        Field(
            gt=0,
            le=SMALLINT_MAX,
            description='Id do esforço aéreo (buscar_esforco_aereo).',
        ),
    ] = None,
    regime: Annotated[
        Literal['d', 'n', 'v'] | None,
        Field(description='d (diurno), n (noturno) ou v (NVG).'),
    ] = None,
    tipo_missao: Annotated[
        str | None,
        Field(description='Código do tipo de missão (listar_tipos_missao).'),
    ] = None,
) -> dict:
    """Etapas voadas da organização, agrupadas por missão (sem simulador).

    Devolve total_etapas (todas as encontradas), truncado e missoes, com no
    máximo 50 etapas. Se truncado for verdadeiro, faltam etapas: refine os
    filtros ou o período. Não some horas a partir desta lista: use
    horas_tripulante ou resumo_esforco_aereo.

    Campo ausente na missão ou na etapa (inclusive lista como pqd ou
    tripulantes) significa em branco no sistema; zero e falso aparecem.

    ROTA em origem ou destino é um corte em voo, sem pouso nem decolagem,
    pela virada de 00:00Z ou por troca de tipo de missão: os trechos
    emendados são um voo só. Etapa sem tripulantes pode ser voo de outro
    esquadrão ou lançamento incompleto: não a conte como voo da unidade sem
    avisar. qtd 0 em pqd e peso 0 em heavy_cds são lançamentos em branco
    (simulados).

    Os filtros se somam; esf_aer_id, regime e tipo_missao precisam estar na
    mesma OI (Ordem de Instrução). O titulo da missão é o número da OM.

    Em cada etapa: data, dep (decolagem) e arr (pouso) em Zulu, com arr
    00:00 valendo como fim do dia; origem e destino em ICAO; tvoo (tempo de
    voo) em minutos; anv (matrícula); tow (peso de decolagem) e carga em kg;
    comb (combustível consumido) e lub (lubrificante) em litros; pax
    (passageiros); nivel (nível de voo); sagem e parte1 (verificada ou não).
    Nas OIs, reg é o regime (d, n, v) e tvoo, minutos. pqd traz
    paraquedistas lançados (qtd); revo, combustível transferido em voo
    (litros); heavy_cds, cargas lançadas (peso em kg, dist em metros e
    radial em graus do ponto de impacto). Nos tripulantes, func é a função
    e func_bordo a posição a bordo na etapa.
    """
    if (data_fim - data_ini).days >= PERIODO_MAXIMO_DIAS:
        msg = f'O período máximo é de {PERIODO_MAXIMO_DIAS} dias'
        raise ToolError(msg)

    async with contexto('estatistica.etapas', 'view') as ctx:
        missoes: list[MissaoComEtapasOut] = (
            await list_etapas(
                ctx.session,
                ctx.uae,
                data_ini=data_ini,
                data_fim=data_fim,
                anv=[aeronave] if aeronave else None,
                trip_search=tripulante,
                funcao=funcao,
                esf_aer_id=esf_aer_id,
                reg=regime,
                tipo_missao_cod=[tipo_missao] if tipo_missao else None,
            )
        ).data

    total = 0
    visiveis = []
    for missao in missoes:
        vagas = max(ETAPAS_POR_BUSCA - total, 0)
        total += len(missao.etapas)
        if vagas:
            cortada = missao.model_copy(
                update={'etapas': missao.etapas[:vagas]}
            )
            visiveis.append(_sem_brancos(cortada))

    return {
        'total_etapas': total,
        'truncado': total > ETAPAS_POR_BUSCA,
        'missoes': visiveis,
    }
