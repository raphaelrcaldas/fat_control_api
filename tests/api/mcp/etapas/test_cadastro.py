"""Tools `validar_etapas` e `cadastrar_etapas`."""

import json
from datetime import date, datetime, time, timedelta, timezone
from uuid import uuid4

import pytest
from fastmcp.exceptions import ToolError
from sqlalchemy import delete, func, select, text

from fcontrol_api.mcp_server.tools.etapas import cadastro
from fcontrol_api.mcp_server.tools.etapas.ficha import regras_atuais
from fcontrol_api.models.estatistica.etapa import (
    Etapa,
    HeavyCDS,
    Missao,
    OIEtapa,
    PqdEtapa,
    REVOEtapa,
    TipoMissao,
    TripEtapa,
)
from fcontrol_api.models.security.logs import UserActionLog
from fcontrol_api.models.security.mcp import McpPrevia
from fcontrol_api.models.shared.aeronaves import Aeronave
from fcontrol_api.models.shared.funcoes import Funcao, FuncaoPosicao
from fcontrol_api.models.shared.tripulantes import Tripulante
from tests.api.mcp.apoio import DIA, PERIODO, _chamar, _nova_etapa

pytestmark = pytest.mark.anyio

# Dia sem etapas no cenário
LIVRE = '2026-09-07'


@pytest.fixture
async def gravador(admin, criar_token_mcp):
    """Token do admin que pode cadastrar."""
    registro, valor = await criar_token_mcp(admin, pode_cadastrar=True)
    return registro, valor


@pytest.fixture
async def tipo(session, cenario):
    return await session.scalar(
        select(TipoMissao.id).where(TipoMissao.cod == '33TT')
    )


@pytest.fixture
def etapa(cenario, tipo):
    """Factory de uma etapa válida do envio; `campos` sobrepõe."""

    def _criar(**campos):
        dados = {
            'data': LIVRE,
            'origem': 'sbgl',
            'destino': 'sbbr',
            'dep': '10:00',
            'arr': '11:00',
            'tvoo': 60,
            'anv': '2853',
            'pousos': 1,
            'tripulantes': [
                {
                    'trip_id': cenario['alfa'],
                    'func': 'pil',
                    'func_bordo': '1P',
                }
            ],
            'oi_etapas': [
                {
                    'esf_aer_id': cenario['esf'],
                    'tipo_missao_id': tipo,
                    'reg': 'd',
                    'tvoo': 60,
                }
            ],
        }
        return {**dados, **campos}

    return _criar


@pytest.fixture
def validar(cliente_mcp, gravador):
    async def _validar(etapas, **args):
        args.setdefault('versao_regras', regras_atuais()[1])
        if 'missao_id' not in args:
            args.setdefault('titulo', '200')
        return await _chamar(
            cliente_mcp,
            gravador[1],
            'validar_etapas',
            etapas=etapas,
            **args,
        )

    return _validar


@pytest.fixture
def cadastrar(cliente_mcp, gravador):
    async def _cadastrar(previa_id, token=None):
        return await _chamar(
            cliente_mcp,
            token or gravador[1],
            'cadastrar_etapas',
            previa_id=previa_id,
        )

    return _cadastrar


async def _contagem(session) -> tuple[int, ...]:
    """Missões, etapas, filhos e logs no banco."""
    return tuple([
        await session.scalar(select(func.count()).select_from(modelo))
        for modelo in (Missao, Etapa, TripEtapa, OIEtapa, UserActionLog)
    ])


def _recusada(resposta, trecho):
    assert resposta['ok'] is False
    assert resposta['previa_id'] is None
    assert any(trecho in e for e in resposta['erros']), resposta['erros']


# --- validar_etapas ---


async def test_previa_mostra_o_que_sera_gravado_sem_gravar(
    validar, etapa, session, cenario, tipo, gravador
):
    antes = await _contagem(session)

    resposta = await validar([etapa()])

    assert resposta['ok'] is True
    assert resposta['erros'] == []
    assert resposta['avisos'] == []
    assert await _contagem(session) == antes
    previa = await session.scalar(select(McpPrevia))
    assert str(previa.id) == resposta['previa_id']
    assert (previa.token_id, previa.uae) == (gravador[0].id, '11gt')
    assert previa.missao_id is None
    validade = previa.expires_at - datetime.now(timezone.utc)
    assert timedelta(minutes=59) < validade <= timedelta(hours=1)
    [eco] = resposta['etapas']
    assert eco['etapa'] == 1
    assert eco['om'] == '200'
    assert (eco['origem'], eco['destino']) == ('SBGL', 'SBBR')
    assert (eco['dep'], eco['arr']) == ('10:00', '11:00')
    assert (eco['sagem'], eco['parte1'], eco['obs']) == (False, False, None)
    assert eco['tripulantes'] == [
        {
            'trip_id': cenario['alfa'],
            'trig': 'ALF',
            'nome_guerra': 'alfa',
            'func': 'pil',
            'func_bordo': '1P',
        }
    ]
    assert eco['oi_etapas'] == [
        {
            'esf_aer_id': cenario['esf'],
            'esf_aer': 'COMAE TRP',
            'tipo_missao_id': tipo,
            'tipo_missao': '33TT - Transporte',
            'reg': 'd',
            'tvoo': 60,
        }
    ]


@pytest.mark.parametrize(
    ('args', 'trecho'),
    [
        ({'versao_regras': 'velha'}, 'Leia regras_da_ficha antes de validar'),
        ({'titulo': '1', 'missao_id': 1}, 'titulo ou missao_id'),
        ({'titulo': None}, 'titulo ou missao_id'),
        ({'missao_id': 1, 'obs': 'x'}, 'obs só vale'),
    ],
)
async def test_chamada_invalida(validar, etapa, args, trecho):
    with pytest.raises(ToolError, match=trecho):
        await validar([etapa()], **args)


async def test_missao_de_outra_unidade_igual_a_inexistente(
    validar, etapa, session, cenario
):
    alheia = await session.scalar(select(Missao.id).where(Missao.uae == '1gt'))

    fora = await validar([etapa()], missao_id=alheia)
    nada = await validar([etapa()], missao_id=32_000)

    _recusada(fora, 'Missão não encontrada')
    assert fora['erros'] == nada['erros']
    assert fora['etapas'][0]['om'] is None


async def test_missao_de_simulador(validar, etapa, session, cenario):
    simulador = Missao(titulo='SIM', obs=None, uae='11gt', is_simulador=True)
    session.add(simulador)
    await session.commit()

    _recusada(await validar([etapa()], missao_id=simulador.id), 'simulador')


async def test_titulo_ja_usado_no_ano_indica_a_missao(validar, etapa, cenario):
    _recusada(
        await validar([etapa()], titulo=' 104 '),
        f'missao_id={cenario["missao"]}',
    )


@pytest.mark.parametrize(
    ('titulo', 'data'),
    [
        # mesmo número, outro ano
        ('104', '2025-09-07'),
        # número usado só por outra unidade
        ('900', LIVRE),
    ],
)
async def test_titulo_livre(validar, etapa, titulo, data):
    assert (await validar([etapa(data=data)], titulo=titulo))['ok']


async def _missao_com_etapa(session, titulo, **campos):
    """Missão de 2026 (ou do `dia`) com uma etapa, para a OM parecida."""
    dia = campos.pop('dia', DIA)
    missao = Missao(titulo=titulo, obs=None, **{'uae': '11gt', **campos})
    session.add(missao)
    await session.flush()
    session.add(_nova_etapa(missao.id, dia))
    await session.commit()


@pytest.mark.parametrize(
    ('existente', 'titulo'),
    [
        ('45', '045'),
        ('045', '45'),
        ('045/1GT1', '045'),
        ('045', '045/1GT1'),
        (' 0045/2GT ', '45'),
    ],
)
async def test_om_parecida_avisa_sem_bloquear(
    validar, etapa, session, existente, titulo
):
    await _missao_com_etapa(session, existente)

    resposta = await validar([etapa()], titulo=titulo)

    assert resposta['ok'], resposta['erros']
    aviso = (
        f'Já existe a OM {existente.strip()} neste ano; confira se é a mesma'
    )
    assert aviso in resposta['avisos']


@pytest.mark.parametrize(
    ('existente', 'titulo', 'campos'),
    [
        ('45', '045', {'dia': date(2025, 9, 6)}),
        ('45', '045', {'uae': '1gt'}),
        ('45', '045', {'is_simulador': True}),
        ('450', '045', {}),
        ('145/1GT1', '45', {}),
        # sem número antes da barra, não há o que comparar
        ('SIM/1', 'SIM/2', {}),
    ],
)
async def test_om_so_parecida_nao_avisa(
    validar, etapa, session, existente, titulo, campos
):
    await _missao_com_etapa(session, existente, **campos)

    resposta = await validar([etapa()], titulo=titulo)

    assert resposta['ok'], resposta['erros']
    assert not [a for a in resposta['avisos'] if 'Já existe a OM' in a]


async def test_om_igual_vence_a_parecida(validar, etapa, session):
    await _missao_com_etapa(session, '45')
    await _missao_com_etapa(session, '045', dia=date(2026, 9, 5))

    resposta = await validar([etapa()], titulo='045')

    _recusada(resposta, 'A OM 045 já tem missão em 2026')
    assert resposta['avisos'] == []


@pytest.mark.parametrize(
    ('campo', 'trecho'),
    [
        ('esf_aer_id', 'Etapa 1: esforço aéreo 999 não existe'),
        ('tipo_missao_id', 'Etapa 1: tipo de missão 999 não existe'),
    ],
)
async def test_catalogo_inexistente(validar, etapa, campo, trecho):
    dados = etapa()
    dados['oi_etapas'][0][campo] = 999

    _recusada(await validar([dados]), trecho)


async def test_soma_das_ois_diferente_do_tvoo(validar, etapa):
    dados = etapa()
    dados['oi_etapas'][0]['tvoo'] = 55

    _recusada(await validar([dados]), 'Etapa 1: a soma das Ordens')


async def test_tvoo_de_oi_fora_do_multiplo_de_5(validar, etapa):
    dados = etapa()
    oi = dados['oi_etapas'][0]
    dados['oi_etapas'] = [{**oi, 'tvoo': 33}, {**oi, 'tvoo': 27}]

    _recusada(await validar([dados]), 'Etapa 1: o tempo de cada OI')


async def test_tvoo_da_etapa_fora_do_multiplo_de_5(validar, etapa):
    dados = etapa(arr='11:02', tvoo=62, oi_etapas=[])

    _recusada(await validar([dados]), 'múltiplo de 5')


@pytest.mark.parametrize(
    ('campos', 'trecho'),
    [
        ({'anv': '0000'}, 'Etapa 1: Aeronave 0000 nao encontrada'),
        (
            {'data': DIA.isoformat(), 'dep': '08:30', 'arr': '09:30'},
            'Colisao de horario para a aeronave 2853',
        ),
    ],
)
async def test_erros_do_cadastro_com_rotulo_da_etapa(
    validar, etapa, campos, trecho
):
    _recusada(await validar([etapa(**campos)]), trecho)


async def test_anv_minuscula_nao_escapa_da_colisao(
    validar, etapa, session, cenario
):
    session.add(Aeronave(matricula='AB12', active=True, sit='DI', obs=None))
    await session.flush()
    ocupada = _nova_etapa(cenario['missao'], date(2026, 9, 7))
    ocupada.anv = 'AB12'
    session.add(ocupada)
    await session.commit()

    resposta = await validar([etapa(anv='ab12', dep='14:00', arr='15:00')])

    _recusada(resposta, 'aeronave AB12')


async def test_conflito_entre_etapas_do_envio(validar, etapa):
    resposta = await validar([etapa(), etapa()])

    _recusada(resposta, 'Etapa 1 e Etapa 2: colisao de aeronave')
    assert not any('etapa[' in e for e in resposta['erros'])


async def test_tripulante_de_outra_unidade_nao_e_identificado(
    validar, etapa, cenario
):
    dados = etapa()
    dados['tripulantes'][0]['trip_id'] = cenario['fora']

    resposta = await validar([dados])

    assert resposta['erros'] == [
        f'Tripulante(s) nao encontrado(s): {cenario["fora"]}'
    ]
    [trip] = resposta['etapas'][0]['tripulantes']
    assert (trip['trig'], trip['nome_guerra']) == (None, None)
    assert 'ALX' not in json.dumps(resposta)
    assert 'alfaoutro' not in json.dumps(resposta)


def _com_funcao(etapa, cenario, func, func_bordo, **campos):
    trip = {'trip_id': cenario['alfa'], 'func': func, 'func_bordo': func_bordo}
    return etapa(tripulantes=[trip], **campos)


@pytest.mark.parametrize(
    ('func', 'func_bordo', 'trecho'),
    [
        ('xx', '1P', "função 'xx' não existe"),
        ('pil', 'MC', 'aceitas: 1P, 2P, IN, AL, O3'),
        ('mc', 'VALOR-LONGO', 'aceitas: MC, IC, AC'),
        ('md', '1P', 'aceitas: MD'),
    ],
)
async def test_funcao_ou_posicao_fora_do_catalogo(
    validar, etapa, cenario, func, func_bordo, trecho
):
    resposta = await validar([_com_funcao(etapa, cenario, func, func_bordo)])

    _recusada(resposta, trecho)
    [erro] = resposta['erros']
    assert erro.startswith('Etapa 1: ')
    assert f'trip_id {cenario["alfa"]}' in erro
    assert 'ALF' not in erro
    assert 'alfa' not in erro


async def test_funcao_inativa(validar, etapa, session, cenario):
    (await session.get(Funcao, 'mc')).active = False
    await session.commit()

    resposta = await validar([_com_funcao(etapa, cenario, 'mc', 'MC')])

    _recusada(resposta, "função 'mc' não existe")
    assert 'aceitas: pil, oe, lm' in resposta['erros'][0]


@pytest.mark.parametrize(
    ('func', 'func_bordo', 'gravado'),
    [
        ('md', 'md', ('md', 'MD')),
        ('ML', 'ML', ('ml', 'ML')),
        ('PIL', '2p', ('pil', '2P')),
        # 'O3' é posição de `pil` e de `oe`
        ('oe', 'o3', ('oe', 'O3')),
    ],
)
async def test_funcao_e_posicao_normalizadas(
    validar, cadastrar, etapa, session, cenario, func, func_bordo, gravado
):
    previa = await validar([_com_funcao(etapa, cenario, func, func_bordo)])
    assert previa['ok'], previa['erros']

    resposta = await cadastrar(previa['previa_id'])

    [linha] = await session.execute(
        select(TripEtapa.func, TripEtapa.func_bordo).where(
            TripEtapa.etapa_id.in_(resposta['etapas_ids'])
        )
    )
    assert tuple(linha) == gravado


async def test_posicao_de_piloto_repetida_em_minusculas(
    etapa, validar, session, cenario
):
    bravo = await session.scalar(
        select(Tripulante.id).where(Tripulante.trig == 'BRV')
    )
    pilotos = [
        {'trip_id': cenario['alfa'], 'func': 'pil', 'func_bordo': '1P'},
        {'trip_id': bravo, 'func': 'pil', 'func_bordo': '1p'},
    ]

    with pytest.raises(ToolError, match='Posição de piloto duplicada'):
        await validar([etapa(tripulantes=pilotos)])


@pytest.mark.parametrize('mudanca', ['funcao', 'posicao'])
async def test_catalogo_mudou_depois_da_previa(
    validar, cadastrar, etapa, session, cenario, mudanca
):
    previa = (await validar([etapa()]))['previa_id']
    if mudanca == 'funcao':
        (await session.get(Funcao, 'pil')).active = False
    else:
        await session.execute(
            delete(FuncaoPosicao).where(
                FuncaoPosicao.func_cod == 'pil', FuncaoPosicao.cod == '1P'
            )
        )
    await session.commit()
    antes = await _contagem(session)

    with pytest.raises(ToolError, match='Nada foi gravado.*Etapa 1'):
        await cadastrar(previa)

    assert await _contagem(session) == antes


@pytest.mark.parametrize(
    ('lista', 'item'),
    [
        ('tripulantes', {'trip_id': 1, 'func': 'pil', 'func_bordo': '1P'}),
        (
            'oi_etapas',
            {'esf_aer_id': 1, 'tipo_missao_id': 1, 'reg': 'd', 'tvoo': 60},
        ),
        ('pqd', {'tipo': 'LV', 'qtd': 1}),
        ('revo', {'comb_transf': 1}),
        ('heavy_cds', {'tipo': 'cds', 'peso': 0, 'dist': 0, 'radial': 0}),
    ],
)
async def test_campo_desconhecido_em_objeto_aninhado(
    validar, etapa, lista, item
):
    dados = etapa(**{lista: [{**item, 'campo_errado': 1}]})

    trecho = rf'{lista} \(item 1\), campo desconhecido: campo_errado'
    with pytest.raises(ToolError, match=trecho):
        await validar([dados])


async def test_recusa_so_do_banco_vira_erro_sem_detalhe_interno(
    validar, etapa, session, cenario
):
    antes = await _contagem(session)
    dados = etapa(obs='VALOR-SECRETO\x00')

    resposta = await validar([dados])

    _recusada(resposta, 'Etapa 1: um texto tem caractere inválido')
    bruto = json.dumps(resposta['erros']).lower()
    for interno in ('secreto', 'insert', 'varchar', 'character', 'asyncpg'):
        assert interno not in bruto
    assert await _contagem(session) == antes
    assert await session.scalar(select(McpPrevia)) is None


async def test_no_maximo_30_erros_e_diz_quantos_faltam(validar, etapa):
    resposta = await validar([etapa() for _ in range(9)])

    # 36 pares, cada um com colisão de aeronave e de tripulante: 72 erros
    assert len(resposta['erros']) == 31
    assert resposta['erros'][-1].startswith('Mais 42 erros')


@pytest.mark.parametrize(
    ('campos', 'trecho'),
    [
        ({'tvoo': 55}, 'não confere'),
        ({'data': '2999-01-01'}, 'posterior a hoje'),
        ({'dep': '10:00-03:00'}, 'Zulu'),
        ({'dep': '10:00:30'}, 'sem segundos'),
        ({'anv': '28\x00'}, 'anv: formato inválido'),
        ({'tow': 2**31}, 'tow: deve ser no máximo 2147483647'),
        ({'campo_errado': 1}, 'campo_errado: campo desconhecido'),
        ({'pax': '10'}, 'pax: informe um número'),
        ({'tow': True}, 'tow: informe um número'),
        ({'lub': '1.5'}, 'lub: informe um número'),
        ({'lub': 1.26}, 'lub: Informe no máximo uma casa decimal'),
        ({'lub': 0.04}, 'lub: Informe no máximo uma casa decimal'),
        ({'origem': 'SB G'}, 'origem: Use 4 letras ou números'),
        ({'destino': 'SB-R'}, 'destino: Use 4 letras ou números'),
        ({'pousos': 1.5}, 'pousos: deve ser um número inteiro'),
        ({'data': '07/09/2026'}, 'data: data inválida'),
        (
            {'revo': [{'comb_transf': '5'}]},
            'revo (item 1), comb_transf: informe um número',
        ),
        (
            {'pqd': [{'tipo': 'XX', 'qtd': 1}]},
            "pqd (item 1), tipo: valor não aceito; use 'VTC'",
        ),
    ],
)
@pytest.mark.parametrize('modo', ['auto', 'legacy'])
async def test_erro_de_entrada_chega_legivel(
    cliente_mcp, gravador, etapa, campos, trecho, modo
):
    async with cliente_mcp(gravador[1], mode=modo) as cliente:
        with pytest.raises(ToolError) as erro:
            await cliente.call_tool(
                'validar_etapas',
                {
                    'versao_regras': regras_atuais()[1],
                    'titulo': '200',
                    'etapas': [etapa(), etapa(**campos)],
                },
            )

    texto = str(erro.value)
    assert texto.startswith('Dados inválidos:\n- Etapa 2')
    assert trecho in texto
    for moldura in ('input_value', 'http', 'pydantic', '^[', 'Value error'):
        assert moldura not in texto
    assert 'Error calling tool' not in texto


@pytest.mark.parametrize(
    ('campo', 'item', 'trecho'),
    [
        ('tripulantes', {'func': 'pil'}, 'trip_id: campo obrigatório'),
        (
            'oi_etapas',
            {'esf_aer_id': 1, 'tipo_missao_id': 1, 'reg': 'x', 'tvoo': 60},
            'reg: formato inválido',
        ),
    ],
)
async def test_erro_de_formato_aponta_o_item(
    validar, etapa, campo, item, trecho
):
    with pytest.raises(ToolError) as erro:
        await validar([etapa(**{campo: [item]})])

    assert f'- Etapa 1, {campo} (item 1), {trecho}' in str(erro.value)


async def test_parametro_ausente_e_desconhecido(cliente_mcp, gravador):
    with pytest.raises(ToolError) as erro:
        await _chamar(
            cliente_mcp, gravador[1], 'validar_etapas', etapa=[], titulo='1'
        )

    texto = str(erro.value)
    assert '- versao_regras: parâmetro obrigatório' in texto
    assert '- etapa: parâmetro desconhecido' in texto


async def test_numero_inteiro_escrito_com_decimal_zero(validar, etapa):
    resposta = await validar([etapa(tow=70000.0)])

    assert resposta['ok'], resposta['erros']
    assert resposta['etapas'][0]['tow'] == 70000


@pytest.mark.parametrize(
    ('campo', 'valor', 'aceito'),
    [
        ('pousos', 20, True),
        ('pousos', 21, False),
        ('tow', 52_000, True),
        ('tow', 87_000, True),
        ('tow', 51_999, False),
        ('tow', 87_001, False),
        # `70.000` no JSON é o número 70
        ('tow', 70.000, False),
        ('pax', 84, True),
        ('pax', 85, False),
        ('carga', 30_000, True),
        ('carga', 30_001, False),
        ('comb', 1, True),
        ('comb', 32_767, True),
        ('lub', 99.9, True),
        ('lub', 100, False),
    ],
)
async def test_faixas_da_tela(validar, etapa, campo, valor, aceito):
    resposta = await validar([etapa(**{campo: valor})])

    assert resposta['ok'] is aceito, resposta['erros']
    if not aceito:
        [erro] = resposta['erros']
        assert erro.startswith(f'Etapa 1: {campo} = ')
        assert 'fora da faixa' in erro
        dica = campo in {'tow', 'carga', 'comb'}
        assert ('70000, não 70.000' in erro) is dica


async def test_faixa_vale_no_cadastro(
    validar, cadastrar, etapa, session, monkeypatch
):
    previa = (await validar([etapa(tow=70_000)]))['previa_id']
    monkeypatch.setitem(cadastro.LIMITES, 'tow', (1, 2))
    antes = await _contagem(session)

    with pytest.raises(ToolError, match='Nada foi gravado.*tow = 70000'):
        await cadastrar(previa)

    assert await _contagem(session) == antes


async def test_obs_da_missao_aparece_na_previa(validar, etapa, cenario):
    nova = await validar([etapa()], obs='transporte')
    existente = await validar([etapa()], missao_id=cenario['missao'])

    assert nova['obs_missao'] == 'transporte'
    assert 'obs_missao' not in existente


@pytest.mark.parametrize(
    ('titulo', 'final'),
    [
        ('OM 200', '200'),
        ('om200', '200'),
        ('OM-200', '200'),
        ('OM nº 200', '200'),
        (' Om. 200 ', '200'),
        ('OMEGA 2', 'OMEGA 2'),
        ('OM_200', '200'),
        ('OM/200', '200'),
        ('OM – 200', '200'),
        ('OM número 200', '200'),
        ('om numero 200', '200'),
        ('OM N 200', '200'),
        ('OM n° 200', '200'),
        ('OM n.º 213', '213'),
        # zero à esquerda é mantido
        ('045', '045'),
        ('OM No. 200', '200'),
        ('OM NOVA 5', 'OM NOVA 5'),
        ('OM A', 'OM A'),
        ('200', '200'),
    ],
)
async def test_titulo_sem_o_prefixo_om(
    validar, cadastrar, etapa, session, titulo, final
):
    previa = await validar([etapa()], titulo=titulo)

    assert previa['etapas'][0]['om'] == final
    resposta = await cadastrar(previa['previa_id'])
    missao = await session.get(Missao, resposta['missao_id'])
    assert missao.titulo == final


async def test_titulo_com_prefixo_conta_como_repetido(validar, etapa):
    _recusada(await validar([etapa()], titulo='OM 104'), 'OM 104 já tem')


@pytest.mark.parametrize(
    'titulo',
    [
        'OM',
        'om ',
        'OM.',
        'OM - ',
        'OM_/',
        'OM nº',
        'OM n°',
        'OM número',
        'om numero',
        'OM N',
        'OM No.',
        'OM n.º',
    ],
)
async def test_titulo_so_com_o_prefixo(validar, etapa, titulo):
    with pytest.raises(ToolError, match='titulo: Informe o número da OM'):
        await validar([etapa()], titulo=titulo)


@pytest.mark.parametrize('titulo', ['213/1GT1', 'OM NOVA 5', '200A', '²'])
async def test_aviso_de_titulo_que_nao_e_so_digitos(validar, etapa, titulo):
    resposta = await validar([etapa()], titulo=titulo)

    assert resposta['ok'], resposta['erros']
    assert resposta['avisos'] == [f'Confira o número da OM: {titulo}']


@pytest.mark.parametrize('titulo', ['213', 'OM 213'])
async def test_titulo_so_com_digitos_nao_avisa(validar, etapa, titulo):
    resposta = await validar([etapa()], titulo=titulo)

    assert resposta['ok'], resposta['erros']
    assert resposta['avisos'] == []


async def test_missao_existente_nao_avisa_do_titulo(
    validar, etapa, session, cenario
):
    (await session.get(Missao, cenario['missao'])).titulo = '104/1GT1'
    await session.commit()

    resposta = await validar([etapa()], missao_id=cenario['missao'])

    assert resposta['ok'], resposta['erros']
    assert resposta['avisos'] == []


@pytest.mark.parametrize(
    ('campos', 'trecho'),
    [
        ({'tripulantes': []}, 'Etapa 1: sem tripulante'),
        ({'oi_etapas': []}, 'Etapa 1: sem Ordem de Instrução'),
    ],
)
async def test_aviso_de_etapa_sem_tripulante_ou_sem_oi(
    validar, etapa, campos, trecho
):
    resposta = await validar([etapa(**campos)])

    assert resposta['ok']
    [aviso] = resposta['avisos']
    assert aviso.startswith(trecho)


async def test_prova_nao_gasta_a_sequencia_da_missao(
    validar, cadastrar, etapa, session, cenario
):
    consulta = text(
        'SELECT pg_sequence_last_value(pg_get_serial_sequence('
        "'estatistica.missao', 'id')::regclass)"
    )
    antes = await session.scalar(consulta)

    previas = [await validar([etapa()]) for _ in range(2)]

    assert await session.scalar(consulta) == antes
    resposta = await cadastrar(previas[0]['previa_id'])
    assert resposta['missao_id'] > 0
    assert await session.scalar(consulta) == resposta['missao_id']


async def test_horario_com_z_e_aceito(validar, etapa):
    resposta = await validar([etapa(dep='10:00Z', arr='11:00Z')])

    assert resposta['ok']
    assert resposta['etapas'][0]['dep'] == '10:00'


async def test_mais_de_30_etapas_recusado(validar, etapa):
    with pytest.raises(ToolError, match='etapas: deve ter no máximo 30'):
        await validar([etapa() for _ in range(31)])


@pytest.mark.parametrize(('pax', 'avisa'), [(63, False), (64, True), (68, 1)])
async def test_aviso_de_pax_com_paraquedistas(validar, etapa, pax, avisa):
    dados = etapa(pax=pax, pqd=[{'tipo': 'LV', 'qtd': 64}])

    resposta = await validar([dados])

    assert resposta['ok']
    assert any('paraquedistas' in a for a in resposta['avisos']) is bool(avisa)


def _metades(etapa):
    sai = etapa(dep='23:00', arr='00:00', destino='rota')
    chega = etapa(data='2026-09-08', dep='00:00', arr='01:00', origem='rota')
    return sai, chega


@pytest.mark.parametrize('metade', [0, 1])
async def test_aviso_de_meia_etapa_em_rota(validar, etapa, metade):
    resposta = await validar([_metades(etapa)[metade]])

    assert resposta['ok']
    [aviso] = resposta['avisos']
    assert aviso.startswith('Etapa 1:')
    assert 'outra metade' in aviso


async def test_duas_metades_no_envio_sem_aviso(validar, etapa):
    resposta = await validar(list(_metades(etapa)))

    assert resposta['ok']
    assert resposta['avisos'] == []


@pytest.mark.parametrize(('uae', 'avisos'), [('11gt', 0), ('1gt', 1)])
async def test_outra_metade_no_sistema(
    validar, etapa, session, cenario, uae, avisos
):
    missao = Missao(titulo='50', obs=None, uae=uae)
    session.add(missao)
    await session.flush()
    anterior = _nova_etapa(missao.id, date(2026, 9, 7))
    anterior.destino, anterior.dep, anterior.arr = 'ROTA', time(23), time(0)
    session.add(anterior)
    await session.commit()

    resposta = await validar([_metades(etapa)[1]])

    assert resposta['ok']
    assert len(resposta['avisos']) == avisos


async def test_previa_vencida_e_apagada_na_proxima_validacao(
    validar, etapa, session, cadastrar
):
    usada = (await validar([etapa()]))['previa_id']
    await cadastrar(usada)
    esquecida = (await validar([etapa(data='2026-09-10')], titulo='201'))[
        'previa_id'
    ]
    for previa in await session.scalars(select(McpPrevia)):
        previa.expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
    await session.commit()

    nova = (await validar([etapa(data='2026-09-11')], titulo='202'))[
        'previa_id'
    ]

    restantes = {str(i) for i in await session.scalars(select(McpPrevia.id))}
    assert restantes == {usada, nova}
    assert esquecida not in restantes


# --- cadastrar_etapas ---


async def test_cadastra_missao_nova(
    validar, cadastrar, etapa, session, admin, gravador, cliente_mcp
):
    previa = await validar([etapa(), etapa(dep='12:00', arr='13:00')], obs='o')

    resposta = await cadastrar(previa['previa_id'])

    assert resposta['ja_cadastrada'] is False
    missao = await session.get(Missao, resposta['missao_id'])
    assert (missao.titulo, missao.obs, missao.uae) == ('200', 'o', '11gt')
    assert missao.is_simulador is False
    etapas = list(
        await session.scalars(
            select(Etapa)
            .where(Etapa.missao_id == missao.id)
            .order_by(Etapa.dep)
        )
    )
    assert [e.id for e in etapas] == resposta['etapas_ids']
    assert {(e.sagem, e.parte1, e.anv) for e in etapas} == {
        (False, False, '2853')
    }
    log = await session.scalar(
        select(UserActionLog).where(
            UserActionLog.resource == 'estatistica.etapas'
        )
    )
    assert (log.user_id, log.action, log.resource_id) == (
        admin.id,
        'create',
        missao.id,
    )
    after = json.loads(log.after)
    assert after['origem'] == 'mcp'
    assert after['token_id'] == gravador[0].id
    assert [e['id'] for e in after['etapas']] == resposta['etapas_ids']
    assert gravador[1] not in log.after

    busca = await _chamar(cliente_mcp, gravador[1], 'buscar_etapas', **PERIODO)
    [achada] = [m for m in busca['missoes'] if m['id'] == missao.id]
    assert (achada['titulo'], achada['obs']) == ('200', 'o')
    for gravada, eco in zip(achada['etapas'], previa['etapas'], strict=True):
        for campo in ('data', 'origem', 'destino', 'tvoo', 'anv', 'pousos'):
            assert gravada[campo] == eco[campo]
        assert gravada['dep'].startswith(eco['dep'])
        assert gravada['arr'].startswith(eco['arr'])
        assert gravada['tripulantes'][0]['trig'] == 'ALF'
        assert gravada['oi_etapas'][0]['tipo_missao_cod'] == '33TT'
        assert (gravada['sagem'], gravada['parte1']) == (False, False)


async def test_cadastra_em_missao_existente(
    validar, cadastrar, etapa, session, cenario
):
    pqd = [{'tipo': 'LV', 'qtd': 10}]
    previa = await validar([etapa(pqd=pqd)], missao_id=cenario['missao'])
    assert previa['etapas'][0]['om'] == '104'
    antes = (await _contagem(session))[:2]

    resposta = await cadastrar(previa['previa_id'])

    assert resposta['missao_id'] == cenario['missao']
    assert (await _contagem(session))[:2] == (antes[0], antes[1] + 1)
    assert await session.scalar(select(PqdEtapa.qtd)) == 10


async def test_repetir_devolve_a_mesma_missao(
    validar, cadastrar, etapa, session
):
    previa = (await validar([etapa()]))['previa_id']
    primeira = await cadastrar(previa)
    depois = await _contagem(session)
    # Mesmo vencida, a prévia usada continua valendo para repetir
    registro = await session.scalar(select(McpPrevia))
    registro.expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
    await session.commit()

    segunda = await cadastrar(previa)

    assert segunda == {**primeira, 'ja_cadastrada': True}
    assert await _contagem(session) == depois


async def test_previa_vencida(validar, cadastrar, etapa, session):
    previa = (await validar([etapa()]))['previa_id']
    registro = await session.scalar(select(McpPrevia))
    registro.expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
    await session.commit()
    antes = await _contagem(session)

    with pytest.raises(ToolError, match='Prévia vencida'):
        await cadastrar(previa)

    assert await _contagem(session) == antes


@pytest.mark.parametrize('usada', [False, True])
async def test_previa_de_outro_token_igual_a_inexistente(
    validar, cadastrar, etapa, session, admin, criar_token_mcp, usada
):
    previa = (await validar([etapa()]))['previa_id']
    if usada:
        await cadastrar(previa)
    _, outro = await criar_token_mcp(admin, pode_cadastrar=True)
    antes = await _contagem(session)

    with pytest.raises(ToolError) as alheia:
        await cadastrar(previa, token=outro)
    with pytest.raises(ToolError) as nenhuma:
        await cadastrar(str(uuid4()), token=outro)

    assert str(alheia.value) == str(nenhuma.value)
    assert 'Prévia não encontrada' in str(alheia.value)
    assert await _contagem(session) == antes


async def test_horario_ocupado_depois_da_previa(
    validar, cadastrar, etapa, session, cenario
):
    previa = (await validar([etapa()]))['previa_id']
    ocupada = _nova_etapa(cenario['missao'], date(2026, 9, 7))
    ocupada.dep, ocupada.arr = time(10, 30), time(11, 30)
    session.add(ocupada)
    await session.commit()
    antes = await _contagem(session)

    with pytest.raises(ToolError, match='Nada foi gravado.*Colisao'):
        await cadastrar(previa)

    assert await _contagem(session) == antes
    assert await session.scalar(select(McpPrevia.missao_id)) is None


async def test_regras_mudaram_depois_da_previa(
    validar, cadastrar, etapa, session, monkeypatch
):
    previa = (await validar([etapa()]))['previa_id']
    monkeypatch.setattr(cadastro, 'regras_atuais', lambda: ('', 'nova'))
    antes = await _contagem(session)

    with pytest.raises(ToolError, match='regras_da_ficha'):
        await cadastrar(previa)

    assert await _contagem(session) == antes


async def test_falha_no_meio_nao_deixa_nada(
    validar, cadastrar, etapa, session, monkeypatch
):
    previa = (await validar([etapa()]))['previa_id']
    antes = await _contagem(session)

    async def _estourar(*args, **kwargs):
        raise RuntimeError('detalhe-interno')

    with monkeypatch.context() as m:
        m.setattr(cadastro, 'log_user_action', _estourar)
        with pytest.raises(ToolError) as erro:
            await cadastrar(previa)

    assert 'detalhe-interno' not in str(erro.value)
    assert await _contagem(session) == antes
    assert await session.scalar(select(McpPrevia.missao_id)) is None
    # A prévia continua utilizável
    assert (await cadastrar(previa))['ja_cadastrada'] is False


async def test_recusa_do_banco_no_cadastro(
    validar, cadastrar, etapa, session, monkeypatch
):
    previa = (await validar([etapa()]))['previa_id']
    antes = await _contagem(session)
    original = cadastro.inserir_etapas

    async def _referencia_quebrada(sessao, missao_id, etapas):
        return await original(sessao, 32_000, etapas)

    monkeypatch.setattr(cadastro, 'inserir_etapas', _referencia_quebrada)

    with pytest.raises(ToolError, match='Nada foi gravado.*código') as erro:
        await cadastrar(previa)

    assert 'fkey' not in str(erro.value)
    assert await _contagem(session) == antes


# --- prévia igual ao que é gravado ---


async def test_previa_igual_ao_gravado_em_todos_os_campos(
    validar, cadastrar, etapa, session, cenario, tipo
):
    bravo = await session.scalar(
        select(Tripulante.id).where(Tripulante.trig == 'BRV')
    )
    oi = {'esf_aer_id': cenario['esf'], 'tipo_missao_id': tipo}
    completa = etapa(
        pousos=3,
        tow=70_000,
        pax=20,
        carga=1500,
        comb=3400,
        lub=2.5,
        nivel='180',
        sagem=True,
        parte1=True,
        obs='completa',
        tripulantes=[
            {'trip_id': cenario['alfa'], 'func': 'pil', 'func_bordo': '1P'},
            {'trip_id': bravo, 'func': 'mc', 'func_bordo': 'IC'},
        ],
        oi_etapas=[
            {**oi, 'reg': 'd', 'tvoo': 35},
            {**oi, 'reg': 'v', 'tvoo': 25},
        ],
        pqd=[{'tipo': 'PREC', 'qtd': 12}],
        revo=[{'comb_transf': 800}],
        heavy_cds=[{'tipo': 'heavy', 'peso': 500, 'dist': 40, 'radial': 270}],
    )
    previa = await validar([completa])
    assert previa['ok'], previa['erros']

    resposta = await cadastrar(previa['previa_id'])

    [eco] = previa['etapas']
    [etapa_id] = resposta['etapas_ids']
    gravada = await session.get(Etapa, etapa_id, populate_existing=True)
    campos = (
        'origem destino tvoo anv pousos tow pax carga comb nivel sagem '
        'parte1 obs'
    ).split()
    assert {c: getattr(gravada, c) for c in campos} == {
        c: eco[c] for c in campos
    }
    assert float(gravada.lub) == eco['lub'] == 2.5
    assert gravada.data.isoformat() == eco['data']
    assert f'{gravada.dep:%H:%M}' == eco['dep']
    assert f'{gravada.arr:%H:%M}' == eco['arr']
    for modelo, lista, colunas in (
        (TripEtapa, 'tripulantes', 'trip_id func func_bordo'),
        (OIEtapa, 'oi_etapas', 'esf_aer_id tipo_missao_id reg tvoo'),
        (PqdEtapa, 'pqd', 'tipo qtd'),
        (REVOEtapa, 'revo', 'comb_transf'),
        (HeavyCDS, 'heavy_cds', 'tipo peso dist radial'),
    ):
        nomes = colunas.split()
        linhas = await session.execute(
            select(*(getattr(modelo, c) for c in nomes))
            .where(modelo.etapa_id == etapa_id)
            .order_by(modelo.id)
        )
        assert [tuple(linha) for linha in linhas] == [
            tuple(item[c] for c in nomes) for item in eco[lista]
        ], lista
        assert eco[lista]


# --- quase metades do voo em ROTA ---

# O que a metade esperada teria de diferente para não ser ela
QUASE_METADES = {
    'saida': [
        {'anv': '2854'},
        {'data': '2026-09-09'},
        {'dep': '00:05', 'tvoo': 55},
        {'origem': 'SBGL'},
    ],
    'chegada': [
        {'anv': '2854'},
        {'data': '2026-09-06'},
        {'dep': '22:55', 'arr': '23:55'},
        {'destino': 'SBBR'},
    ],
}


@pytest.mark.parametrize('onde', ['envio', 'banco'])
@pytest.mark.parametrize(
    ('metade', 'diferenca'),
    [(m, d) for m, lista in QUASE_METADES.items() for d in lista],
)
async def test_quase_metade_nao_conta(
    validar, etapa, session, onde, metade, diferenca
):
    session.add(Aeronave(matricula='2854', active=True, sit='DI', obs=None))
    await session.commit()
    sai, chega = _metades(etapa)
    propria, outra = (sai, chega) if metade == 'saida' else (chega, sai)
    outra = {**outra, **diferenca, 'oi_etapas': []}
    envio = [propria]
    if onde == 'envio':
        envio.append(outra)
    else:
        missao = Missao(titulo='50', obs=None, uae='11gt')
        session.add(missao)
        await session.flush()
        linha = _nova_etapa(missao.id, date.fromisoformat(outra['data']))
        linha.anv = outra['anv']
        linha.origem = outra['origem'].upper()
        linha.destino = outra['destino'].upper()
        linha.dep = time.fromisoformat(outra['dep'])
        linha.arr = time.fromisoformat(outra['arr'])
        session.add(linha)
        await session.commit()

    resposta = await validar(envio)

    assert any(
        a.startswith('Etapa 1:') and 'outra metade' in a
        for a in resposta['avisos']
    ), resposta


@pytest.mark.parametrize(
    'campos',
    [
        {'destino': 'ROTA', 'dep': '22:00', 'arr': '23:00'},
        {'origem': 'ROTA', 'dep': '01:00', 'arr': '02:00'},
    ],
)
async def test_ponta_em_rota_fora_de_meia_noite(validar, etapa, campos):
    resposta = await validar([etapa(**campos)])

    assert resposta['ok']
    assert resposta['avisos'] == []


@pytest.mark.parametrize('pqd', [[], [{'tipo': 'LV', 'qtd': 0}]])
async def test_pax_sem_lancamento_nao_avisa(validar, etapa, pqd):
    resposta = await validar([etapa(pax=5, pqd=pqd)])

    assert resposta['ok']
    assert resposta['avisos'] == []


async def test_previa_vencida_de_outro_token_fica(
    validar, etapa, session, admin, criar_token_mcp
):
    registro, _ = await criar_token_mcp(admin, pode_cadastrar=True)
    alheia = McpPrevia(
        token_id=registro.id,
        uae='11gt',
        conteudo={},
        expires_at=datetime.now(timezone.utc) - timedelta(hours=1),
    )
    session.add(alheia)
    await session.commit()
    alheia_id = alheia.id

    assert (await validar([etapa()]))['ok']

    assert alheia_id in set(await session.scalars(select(McpPrevia.id)))


async def test_titulo_de_missao_de_simulador_nao_conta(
    validar, etapa, session, cenario
):
    simulador = Missao(titulo='200', obs=None, uae='11gt', is_simulador=True)
    session.add(simulador)
    await session.flush()
    session.add(_nova_etapa(simulador.id, date(2026, 9, 1)))
    await session.commit()

    assert (await validar([etapa()]))['ok']
