"""Constantes e funções comuns aos testes das tools."""

from datetime import date, time

from fcontrol_api.models.estatistica.etapa import Etapa

CHAVES_TRIPULANTE = {'id', 'trig', 'nome_guerra', 'p_g', 'func'}
DIA = date(2026, 9, 6)
NOME_COMPLETO = 'Alfredo Sobrenome Inconfundivel'
PERIODO = {'data_ini': '2026-09-01', 'data_fim': '2026-09-30'}


def _nova_etapa(missao_id, dia) -> Etapa:
    return Etapa(
        missao_id=missao_id,
        obs=None,
        data=dia,
        origem='SBGL',
        destino='SBBR',
        dep=time(14),
        arr=time(15),
        anv='2853',
        pousos=1,
        tow=None,
        pax=None,
        carga=None,
        comb=None,
        lub=None,
        nivel=None,
        sagem=True,
        parte1=True,
    )


async def _chamar(cliente_mcp, token, tool, **args):
    async with cliente_mcp(token) as cliente:
        return (await cliente.call_tool(tool, args)).data
