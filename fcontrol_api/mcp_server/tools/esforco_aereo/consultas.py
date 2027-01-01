"""Catálogo de esforços aéreos e o resumo anual da organização."""

from typing import Annotated

from pydantic import Field

from fcontrol_api.mcp_server.acesso import contexto
from fcontrol_api.mcp_server.tools.campos import Ano
from fcontrol_api.routers.estatistica.esf_aer import (
    get_esf_aer_resumo,
    list_esf_aer_items,
)


async def buscar_esforco_aereo(
    busca: Annotated[
        str | None,
        Field(description='Trecho da descrição; sem ele, traz todos.'),
    ] = None,
) -> list[dict]:
    """Catálogo de esforços aéreos (programas de voo): id e descrição."""
    async with contexto('estatistica.etapas', 'view') as ctx:
        itens = (await list_esf_aer_items(ctx.session)).data

    termo = (busca or '').casefold()

    return [i.model_dump() for i in itens if termo in i.descricao.casefold()]


async def resumo_esforco_aereo(ano: Ano) -> dict:
    """Alocado, voado e saldo de cada esforço aéreo da organização no ano.

    Valores em minutos; as listas mensais vão de janeiro a dezembro.
    meses_sagem é o que consta no SAGEM; meses_voados, o registrado nas
    etapas. Inclui os programas de simulador (SML).
    """
    async with contexto('estatistica.esf_aer', 'view') as ctx:
        resposta = await get_esf_aer_resumo(ctx.session, ctx.uae, ano)

    return resposta.data.model_dump(mode='json')
