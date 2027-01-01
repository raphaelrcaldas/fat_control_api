"""O que vale para as tools de todas as áreas: permissão, unidade, limites."""

import pytest
from fastmcp.exceptions import ToolError

from fcontrol_api.mcp_server.tools import TOOLS
from fcontrol_api.mcp_server.tools.etapas.ficha import regras_atuais
from fcontrol_api.models.security.resources import UserRole
from tests.api.mcp.apoio import PERIODO, _chamar

pytestmark = pytest.mark.anyio

# Permissão (recurso, ação) que cada tool exige
RECURSO_DA_TOOL = {
    'regras_da_ficha': ('estatistica.etapas', 'view'),
    'buscar_tripulante': ('ops.tripulantes', 'view'),
    'buscar_esforco_aereo': ('estatistica.etapas', 'view'),
    'listar_tipos_missao': ('estatistica.etapas', 'view'),
    'buscar_etapas': ('estatistica.etapas', 'view'),
    'horas_tripulante': ('ops.tripulantes', 'view'),
    'resumo_esforco_aereo': ('estatistica.esf_aer', 'view'),
    'validar_etapas': ('estatistica.etapas', 'create'),
    'cadastrar_etapas': ('estatistica.etapas', 'create'),
}
# Tools que exigem token com `pode_cadastrar`
TOOLS_DE_ESCRITA = [
    tool for tool, (_, acao) in RECURSO_DA_TOOL.items() if acao != 'view'
]


# Mantém nos ids o nome da tool e o recurso
IDS = [f'{tool}-{recurso}' for tool, (recurso, _) in RECURSO_DA_TOOL.items()]


def _argumentos(cenario: dict) -> dict:
    return {
        'regras_da_ficha': {},
        'buscar_tripulante': {'busca': 'a'},
        'buscar_esforco_aereo': {},
        'listar_tipos_missao': {},
        'buscar_etapas': PERIODO,
        'horas_tripulante': {'trip_id': cenario['alfa'], 'ano': 2026},
        'resumo_esforco_aereo': {'ano': 2026},
        'validar_etapas': {
            'versao_regras': regras_atuais()[1],
            'titulo': '200',
            'etapas': [
                {
                    'data': '2026-09-07',
                    'origem': 'SBGL',
                    'destino': 'SBBR',
                    'dep': '10:00',
                    'arr': '11:00',
                    'tvoo': 60,
                    'anv': '2853',
                    'pousos': 1,
                }
            ],
        },
        'cadastrar_etapas': {
            'previa_id': '00000000-0000-0000-0000-000000000000'
        },
    }


def test_toda_tool_tem_permissao_e_argumentos_testados():
    nomes = {tool.__name__ for tool in TOOLS}

    assert set(RECURSO_DA_TOOL) == nomes
    assert set(_argumentos({'alfa': 1})) == nomes


async def test_demais_consultas(cliente_mcp, valor, cenario):
    async with cliente_mcp(valor) as cliente:

        async def chamar(tool, **args):
            return (await cliente.call_tool(tool, args)).data

        tipos = await chamar('listar_tipos_missao')
        mensal = await chamar(
            'horas_tripulante', trip_id=cenario['alfa'], ano=2026, mes=9
        )
        anual = await chamar(
            'horas_tripulante', trip_id=cenario['alfa'], ano=2026
        )

    assert '33TT' in [t['cod'] for t in tipos]
    assert mensal['aeronaves']['total']['tvoo'] == 120
    assert anual['aeronaves']['total']['tvoo'] == 120


@pytest.mark.parametrize(
    ('tool', 'args'),
    [
        ('horas_tripulante', {'trip_id': 2_147_483_648, 'ano': 2026}),
        ('horas_tripulante', {'trip_id': 1, 'ano': 2019}),
        ('horas_tripulante', {'trip_id': 1, 'ano': 2026, 'mes': 13}),
        ('resumo_esforco_aereo', {'ano': 10_000}),
        ('buscar_etapas', {**PERIODO, 'esf_aer_id': 32_768}),
        ('buscar_etapas', {**PERIODO, 'regime': 'x'}),
    ],
)
async def test_limites_dos_parametros(cliente_mcp, valor, tool, args):
    with pytest.raises(ToolError, match='Dados inválidos'):
        await _chamar(cliente_mcp, valor, tool, **args)


@pytest.fixture
async def valor_1gt(users, session, criar_token_mcp):
    """Token da '1gt', de um admin só dessa unidade."""
    _, outro = users
    session.add(UserRole(user_id=outro.id, role_id=1, organizacao_id='1gt'))
    await session.commit()
    _, token = await criar_token_mcp(outro, uae='1gt')
    return token


@pytest.mark.parametrize(
    ('unidade', 'etapas', 'tripulantes', 'voado', 'proprio', 'alheio'),
    [
        ('11gt', 3, {'alfa', 'bravo'}, 180, 'alfa', 'fora'),
        ('1gt', 1, {'fora'}, 35, 'fora', 'alfa'),
    ],
)
async def test_cada_token_so_ve_a_propria_unidade(
    cliente_mcp,
    valor,
    valor_1gt,
    cenario,
    unidade,
    etapas,
    tripulantes,
    voado,
    proprio,
    alheio,
):
    token = {'11gt': valor, '1gt': valor_1gt}[unidade]
    ids = {
        'alfa': [cenario['etapas'][0], cenario['etapas'][1]],
        'bravo': [cenario['etapas'][2]],
        'fora': [cenario['etapa_1gt']],
    }

    lista = await _chamar(cliente_mcp, token, 'buscar_etapas', **PERIODO)
    achados = await _chamar(cliente_mcp, token, 'buscar_tripulante', busca='a')
    resumo = await _chamar(
        cliente_mcp, token, 'resumo_esforco_aereo', ano=2026
    )
    horas = await _chamar(
        cliente_mcp,
        token,
        'horas_tripulante',
        trip_id=cenario[proprio],
        ano=2026,
        mes=9,
    )

    assert lista['total_etapas'] == etapas
    assert {e['id'] for m in lista['missoes'] for e in m['etapas']} == {
        i for nome in tripulantes for i in ids[nome]
    }
    assert {t['trig'] for t in achados} == {
        {'alfa': 'ALF', 'bravo': 'BRV', 'fora': 'ALX'}[n] for n in tripulantes
    }
    assert resumo['total_voado'] == voado
    assert horas['tripulante']['id'] == cenario[proprio]
    assert {e['id'] for e in horas['aeronaves']['etapas']} == set(ids[proprio])
    with pytest.raises(ToolError, match='Tripulante não encontrado'):
        await _chamar(
            cliente_mcp,
            token,
            'horas_tripulante',
            trip_id=cenario[alheio],
            ano=2026,
        )


@pytest.mark.parametrize(
    ('tool', 'permissao'), RECURSO_DA_TOOL.items(), ids=IDS
)
async def test_tool_passa_so_com_a_propria_permissao(
    cliente_mcp, users, conceder, criar_token_mcp, cenario, tool, permissao
):
    _, ator = users
    recurso, acao = permissao
    await conceder(ator, recurso, acao)
    _, token = await criar_token_mcp(ator, pode_cadastrar=acao != 'view')
    argumentos = _argumentos(cenario)
    if tool == 'cadastrar_etapas':
        previa = await _chamar(
            cliente_mcp,
            token,
            'validar_etapas',
            **argumentos['validar_etapas'],
        )
        argumentos[tool] = {'previa_id': previa['previa_id']}

    await _chamar(cliente_mcp, token, tool, **argumentos[tool])


@pytest.mark.parametrize(
    ('tool', 'permissao'), RECURSO_DA_TOOL.items(), ids=IDS
)
async def test_tool_recusa_sem_a_propria_permissao(
    cliente_mcp, users, conceder, criar_token_mcp, cenario, tool, permissao
):
    _, ator = users
    recurso, acao = permissao
    for outra in set(RECURSO_DA_TOOL.values()) - {permissao}:
        await conceder(ator, *outra)
    _, token = await criar_token_mcp(ator, pode_cadastrar=acao != 'view')

    with pytest.raises(ToolError, match=rf'{recurso}\.{acao}'):
        await _chamar(cliente_mcp, token, tool, **_argumentos(cenario)[tool])


@pytest.mark.parametrize('tool', TOOLS_DE_ESCRITA)
async def test_token_de_consulta_nao_grava(
    cliente_mcp, users, conceder, criar_token_mcp, cenario, tool
):
    _, ator = users
    await conceder(ator, *RECURSO_DA_TOOL[tool])
    _, token = await criar_token_mcp(ator, pode_cadastrar=False)

    with pytest.raises(ToolError, match='Este token permite apenas consultas'):
        await _chamar(cliente_mcp, token, tool, **_argumentos(cenario)[tool])
