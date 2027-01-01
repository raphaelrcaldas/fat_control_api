"""Prévia e cadastro das etapas lidas de uma ficha de voo."""

import re
from datetime import datetime, time, timedelta, timezone
from typing import Annotated
from uuid import UUID

from fastmcp.exceptions import ToolError
from pydantic import AfterValidator, Field, StringConstraints
from sqlalchemy import delete, extract, false, func, or_, select
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from fcontrol_api.mcp_server.acesso import Ctx, contexto
from fcontrol_api.mcp_server.tools.etapas.ficha import regras_atuais
from fcontrol_api.models.estatistica.esf_aer import EsforcoAereo
from fcontrol_api.models.estatistica.etapa import Etapa, Missao, TipoMissao
from fcontrol_api.models.security.mcp import McpPrevia
from fcontrol_api.models.shared.funcoes import Funcao, FuncaoPosicao
from fcontrol_api.models.shared.tripulantes import Tripulante
from fcontrol_api.models.shared.users import User
from fcontrol_api.schemas.mcp import EtapaFicha
from fcontrol_api.services.etapas_cadastro import (
    coletar_erros,
    inserir_etapas,
)
from fcontrol_api.services.logs import log_user_action
from fcontrol_api.utils.path_ids import SMALLINT_MAX

ETAPAS_POR_PREVIA = 30
ERROS_POR_PREVIA = 30
VALIDADE_PREVIA = timedelta(hours=1)
# Namespace estável "MCP": um cadastro por vez, para a checagem de conflito
# enxergar o que o anterior gravou
TRAVA_CADASTRO = 0x4D4350
# Id da missão na inserção de prova: não gasta a sequência (SMALLINT)
ID_DA_PROVA = -1
# Envelopes operacionais, os que travam o salvar na tela: `FIELD_LIMITS` em
# client/src/app/(home)/estatistica/etapas/missao/context/validators.ts
LIMITES = {
    'pousos': (0, 20),
    'tow': (52_000, 87_000),
    'pax': (0, 84),
    'carga': (0, 30_000),
    'comb': (1, 32_767),
    'lub': (0, 99.9),
}
# Campos em que o milhar com ponto muda o número
CAMPOS_COM_MILHAR = frozenset({'tow', 'carga', 'comb'})
# Número da OM sem zeros à esquerda nem sufixo ("045/1GT1" é a 45); a mesma
# expressão vale no Python e no Postgres
NUMERO_DA_OM = r'^\s*0*([0-9]+)\s*(?:/.*)?$'

LEIA_AS_REGRAS = 'Leia regras_da_ficha antes de validar'

# Texto para cada recusa do banco (SQLSTATE), sem SQL nem valor interno
_RECUSAS = {
    '22001': 'um texto é longo demais',
    '22003': 'um número está fora do intervalo aceito',
    '22021': 'um texto tem caractere inválido',
    '23503': 'um código informado não existe no cadastro',
    '23505': 'há um registro repetido',
    '23514': 'um valor está fora das regras do cadastro',
}


def _recusa(erro: DBAPIError) -> str | None:
    """Texto da recusa de integridade ou de dado; None nas demais falhas."""
    codigo = getattr(erro.orig, 'sqlstate', None) or ''
    if not codigo.startswith(('22', '23')):
        return None

    return _RECUSAS.get(codigo, 'um valor foi recusado pelo banco de dados')


def _numero_da_om(titulo: str) -> str:
    """Tira o prefixo "OM", que a tela acrescenta ao exibir o número."""
    prefixo = r'OM[\W_]*(?:n[\W_]*(?:[º°o]|[úu]mero)?[\W_]*)?'
    if re.fullmatch(prefixo, titulo, flags=re.IGNORECASE):
        raise ValueError('Informe o número da OM')

    # Só sai quando vem um dígito em seguida: "OM NOVA 5" fica como está
    return re.sub(rf'^{prefixo}(?=\d)', '', titulo, flags=re.IGNORECASE)


def _rotulo(mensagem: str) -> str:
    """`etapa[0]` (rótulo compartilhado com a tela) vira `Etapa 1`."""
    return re.sub(
        r'etapa\[(\d+)\]', lambda m: f'Etapa {int(m[1]) + 1}', mensagem
    )


async def _catalogos(
    session: AsyncSession, etapas: list[EtapaFicha]
) -> tuple[dict[int, str], dict[int, str]]:
    """Nomes dos esforços aéreos e tipos de missão citados nas OIs."""
    ois = [oi for e in etapas for oi in e.oi_etapas]
    esforcos = await session.execute(
        select(EsforcoAereo.id, EsforcoAereo.descricao).where(
            EsforcoAereo.id.in_({oi.esf_aer_id for oi in ois})
        )
    )
    tipos = await session.execute(
        select(TipoMissao.id, TipoMissao.cod, TipoMissao.desc).where(
            TipoMissao.id.in_({oi.tipo_missao_id for oi in ois})
        )
    )

    return dict(esforcos.all()), {t.id: f'{t.cod} - {t.desc}' for t in tipos}


async def _erros_da_missao(
    ctx: Ctx,
    etapas: list[EtapaFicha],
    titulo: str | None,
    missao_id: int | None,
) -> tuple[list[str], str | None, str | None]:
    """Erros da missão, o título (número da OM) que as etapas terão e o de
    uma OM parecida já usada no ano.
    """
    if missao_id is not None:
        # A unidade entra na consulta: missão alheia é igual a inexistente
        missao = await ctx.session.scalar(
            select(Missao).where(Missao.id == missao_id, Missao.uae == ctx.uae)
        )
        if missao is None:
            return ['Missão não encontrada na sua organização'], None, None
        if missao.is_simulador:
            msg = 'A missão é de simulador: cadastre pelo sistema'
            return [msg], missao.titulo, None
        return [], missao.titulo, None

    igual = func.lower(func.trim(Missao.titulo)) == titulo.lower()
    numero = re.match(NUMERO_DA_OM, titulo)
    parecida = (
        func.substring(Missao.titulo, NUMERO_DA_OM) == numero[1]
        if numero
        else false()
    )
    existente = (
        await ctx.session.execute(
            select(Missao.id, Missao.titulo, Etapa.data, igual.label('igual'))
            .join(Etapa, Etapa.missao_id == Missao.id)
            .where(
                Missao.uae == ctx.uae,
                Missao.is_simulador.is_(False),
                or_(igual, parecida),
                extract('year', Etapa.data).in_({e.data.year for e in etapas}),
            )
            # A igual, que recusa, vem antes da parecida, que só avisa
            .order_by(igual.desc(), Missao.id)
            .limit(1)
        )
    ).first()
    if existente and existente.igual:
        msg = (
            f'A OM {titulo} já tem missão em {existente.data.year}: para '
            f'acrescentar etapas a ela, use missao_id={existente.id} em vez '
            'de titulo'
        )
        return [msg], titulo, None

    return [], titulo, existente.titulo.strip() if existente else None


def _erros_de_tempo_e_oi(
    etapas: list[EtapaFicha],
    esforcos: dict[int, str],
    tipos: dict[int, str],
) -> list[str]:
    erros = []
    for n, etapa in enumerate(etapas, 1):
        if etapa.tvoo % 5:
            erros.append(
                f'Etapa {n}: o tempo de voo ({etapa.tvoo} min) deve ser '
                'múltiplo de 5 minutos'
            )
        if any(oi.tvoo % 5 for oi in etapa.oi_etapas):
            erros.append(
                f'Etapa {n}: o tempo de cada OI deve ser múltiplo de 5 minutos'
            )
        soma = sum(oi.tvoo for oi in etapa.oi_etapas)
        if etapa.oi_etapas and soma != etapa.tvoo:
            erros.append(
                f'Etapa {n}: a soma das Ordens de Instrução ({soma} min) '
                f'não confere com o tempo de voo ({etapa.tvoo} min)'
            )
        for oi in etapa.oi_etapas:
            if oi.esf_aer_id not in esforcos:
                erros.append(
                    f'Etapa {n}: esforço aéreo {oi.esf_aer_id} não existe'
                )
            if oi.tipo_missao_id not in tipos:
                erros.append(
                    f'Etapa {n}: tipo de missão {oi.tipo_missao_id} não existe'
                )

    return erros


def _erros_de_faixa(etapas: list[EtapaFicha]) -> list[str]:
    erros = []
    for n, etapa in enumerate(etapas, 1):
        for campo, (minimo, maximo) in LIMITES.items():
            valor = getattr(etapa, campo)
            if valor is None or minimo <= valor <= maximo:
                continue
            erro = (
                f'Etapa {n}: {campo} = {valor} está fora da faixa '
                f'({minimo} a {maximo})'
            )
            if campo in CAMPOS_COM_MILHAR:
                erro += '. Milhar se escreve sem ponto (70000, não 70.000)'
            erros.append(erro)

    return erros


async def _erros_de_funcao(
    session: AsyncSession, etapas: list[EtapaFicha]
) -> list[str]:
    """Função e posição a bordo que o catálogo não tem.

    Função sem posições no catálogo (esporádica) usa o próprio código, em
    maiúsculas, como posição. O erro identifica o militar só pelo trip_id.
    """
    linhas = await session.execute(
        select(Funcao.cod, FuncaoPosicao.cod.label('posicao'))
        .outerjoin(FuncaoPosicao, FuncaoPosicao.func_cod == Funcao.cod)
        .where(Funcao.active)
        .order_by(Funcao.ordem, FuncaoPosicao.ordem)
    )
    catalogo: dict[str, list[str]] = {}
    for linha in linhas:
        posicoes = catalogo.setdefault(linha.cod, [])
        if linha.posicao:
            posicoes.append(linha.posicao)

    erros = []
    for n, etapa in enumerate(etapas, 1):
        for trip in etapa.tripulantes:
            quem = f'tripulante trip_id {trip.trip_id}'
            if trip.func not in catalogo:
                erros.append(
                    f'Etapa {n}: função {trip.func!r} não existe ({quem}). '
                    f'Funções aceitas: {", ".join(catalogo)}'
                )
                continue
            aceitas = catalogo[trip.func] or [trip.func.upper()]
            if trip.func_bordo not in aceitas:
                erros.append(
                    f'Etapa {n}: posição {trip.func_bordo!r} não é da '
                    f'função {trip.func} ({quem}). Posições aceitas: '
                    f'{", ".join(aceitas)}'
                )

    return erros


async def _avaliar(
    ctx: Ctx,
    etapas: list[EtapaFicha],
    titulo: str | None,
    missao_id: int | None,
) -> tuple[list[str], str | None, str | None, dict[int, str], dict[int, str]]:
    """O que impede gravar, o título da missão, a OM parecida e os catálogos
    citados.
    """
    erros, om, parecida = await _erros_da_missao(
        ctx, etapas, titulo, missao_id
    )
    esforcos, tipos = await _catalogos(ctx.session, etapas)
    erros += _erros_de_tempo_e_oi(etapas, esforcos, tipos)
    erros += await _erros_de_funcao(ctx.session, etapas)
    erros += _erros_de_faixa(etapas)
    erros += map(
        _rotulo,
        await coletar_erros(
            ctx.session,
            etapas=etapas,
            is_simulador=False,
            active_org=ctx.uae,
        ),
    )

    return erros, om, parecida, esforcos, tipos


async def _erro_so_do_banco(
    ctx: Ctx,
    etapas: list[EtapaFicha],
    titulo: str | None,
    obs: str | None,
    missao_id: int | None,
) -> str | None:
    """Insere de prova, sempre desfeita, para o banco recusar já na prévia."""
    n = 1
    prova = await ctx.session.begin_nested()
    try:
        if missao_id is None:
            missao = Missao(titulo=titulo, obs=obs, uae=ctx.uae)
            missao.id = missao_id = ID_DA_PROVA
            ctx.session.add(missao)
            await ctx.session.flush()
        for n, etapa in enumerate(etapas, 1):
            await inserir_etapas(ctx.session, missao_id, [etapa])
            await ctx.session.flush()
    except DBAPIError as erro:
        texto = _recusa(erro)
        if texto is None:
            raise
        return f'Etapa {n}: {texto}'
    finally:
        await prova.rollback()

    return None


async def _sem_outra_metade(
    ctx: Ctx, etapas: list[EtapaFicha], etapa: EtapaFicha
) -> list[str]:
    """Avisos das pontas em ROTA às 00:00Z sem a outra metade do voo."""
    zero = time(0)
    avisos = []
    pontas = []
    if etapa.destino == 'ROTA' and etapa.arr == zero:
        pontas.append((timedelta(days=1), 'origem', 'dep', 'chega em', 'sai'))
    if etapa.origem == 'ROTA' and etapa.dep == zero:
        anterior = timedelta(days=-1)
        pontas.append((anterior, 'destino', 'arr', 'sai de', 'chega'))

    for passo, ponto, hora, faz, par in pontas:
        dia = etapa.data + passo
        no_envio = any(
            e.anv == etapa.anv
            and e.data == dia
            and getattr(e, ponto) == 'ROTA'
            and getattr(e, hora) == zero
            for e in etapas
        )
        # Só a própria unidade: o aviso não pode revelar voo alheio
        if no_envio or await ctx.session.scalar(
            select(Etapa.id)
            .join(Missao, Missao.id == Etapa.missao_id)
            .where(
                Missao.uae == ctx.uae,
                Etapa.anv == etapa.anv,
                Etapa.data == dia,
                getattr(Etapa, ponto) == 'ROTA',
                getattr(Etapa, hora) == zero,
            )
            .limit(1)
        ):
            continue
        avisos.append(
            f'{faz} ROTA às 00:00Z e a outra metade (aeronave {etapa.anv}, '
            f'que {par} em ROTA em {dia:%d/%m/%Y}) não está no envio nem no '
            'sistema: peça a outra ficha'
        )

    return avisos


async def _avisos(
    ctx: Ctx,
    etapas: list[EtapaFicha],
    titulo: str | None,
    parecida: str | None,
) -> list[str]:
    avisos = []
    if parecida is not None:
        avisos.append(
            f'Já existe a OM {parecida} neste ano; confira se é a mesma'
        )
    # Sufixo no número (ex.: "/1GT1") escaparia da recusa de OM repetida.
    # Sem titulo, a missão já existe
    if titulo is not None and not re.fullmatch(r'[0-9]+', titulo):
        avisos.append(f'Confira o número da OM: {titulo}')
    for n, etapa in enumerate(etapas, 1):
        if not etapa.tripulantes:
            avisos.append(f'Etapa {n}: sem tripulante lançado')
        if not etapa.oi_etapas:
            avisos.append(
                f'Etapa {n}: sem Ordem de Instrução: a etapa fica fora dos '
                'indicadores'
            )
        lancados = sum(p.qtd for p in etapa.pqd)
        if lancados and etapa.pax is not None and etapa.pax >= lancados:
            avisos.append(
                f'Etapa {n}: pax ({etapa.pax}) não é menor que o total de '
                f'paraquedistas lançados ({lancados}): pode incluir os '
                'paraquedistas'
            )
        avisos += [
            f'Etapa {n}: {aviso}'
            for aviso in await _sem_outra_metade(ctx, etapas, etapa)
        ]

    return avisos


async def _para_conferir(
    ctx: Ctx,
    etapas: list[EtapaFicha],
    om: str | None,
    esforcos: dict[int, str],
    tipos: dict[int, str],
) -> list[dict]:
    """As etapas como serão gravadas, com os nomes além dos ids."""
    # Filtrado pela unidade: id alheio não vira trigrama nem nome
    linhas = await ctx.session.execute(
        select(Tripulante.id, Tripulante.trig, User.nome_guerra)
        .join(User, User.id == Tripulante.user_id)
        .where(
            Tripulante.uae == ctx.uae,
            Tripulante.id.in_({
                t.trip_id for e in etapas for t in e.tripulantes
            }),
        )
    )
    nomes = {linha.id: (linha.trig, linha.nome_guerra) for linha in linhas}

    saida = []
    for n, etapa in enumerate(etapas, 1):
        dados = etapa.model_dump(mode='json')
        dados['dep'] = f'{etapa.dep:%H:%M}'
        dados['arr'] = f'{etapa.arr:%H:%M}'
        dados['tripulantes'] = [
            {
                'trip_id': t.trip_id,
                'trig': nomes.get(t.trip_id, (None, None))[0],
                'nome_guerra': nomes.get(t.trip_id, (None, None))[1],
                'func': t.func,
                'func_bordo': t.func_bordo,
            }
            for t in etapa.tripulantes
        ]
        dados['oi_etapas'] = [
            {
                'esf_aer_id': oi.esf_aer_id,
                'esf_aer': esforcos.get(oi.esf_aer_id),
                'tipo_missao_id': oi.tipo_missao_id,
                'tipo_missao': tipos.get(oi.tipo_missao_id),
                'reg': oi.reg,
                'tvoo': oi.tvoo,
            }
            for oi in etapa.oi_etapas
        ]
        saida.append({'etapa': n, 'om': om, **dados})

    return saida


async def validar_etapas(
    versao_regras: Annotated[
        str, Field(description='Campo versao devolvido por regras_da_ficha.')
    ],
    etapas: Annotated[
        list[EtapaFicha],
        Field(
            min_length=1,
            max_length=ETAPAS_POR_PREVIA,
            description='Etapas novas de uma única missão, no máximo 30.',
        ),
    ],
    titulo: Annotated[
        Annotated[
            str,
            StringConstraints(
                strip_whitespace=True,
                min_length=1,
                max_length=100,
                pattern=r'^[^\x00-\x1f\x7f-\x9f]*$',
            ),
            AfterValidator(_numero_da_om),
        ]
        | None,
        Field(
            description=(
                'Número da OM, para criar uma missão nova: só o número, sem '
                '"OM".'
            )
        ),
    ] = None,
    missao_id: Annotated[
        int | None,
        Field(
            ge=1,
            le=SMALLINT_MAX,
            description=(
                'Id de uma missão existente (buscar_etapas), para acrescentar '
                'etapas a ela.'
            ),
        ),
    ] = None,
    obs: Annotated[
        Annotated[
            str, StringConstraints(max_length=2000, pattern=r'^[^\x00]*$')
        ]
        | None,
        Field(description='Observação da missão nova; só com titulo.'),
    ] = None,
) -> dict:
    """Valida etapas lidas de uma ficha e gera a prévia. Não cadastra nada.

    Ordem do processo: 1) leia regras_da_ficha; 2) busque os tripulantes
    (buscar_tripulante), o esforço aéreo, os tipos de missão e as etapas que
    já existem no período (buscar_etapas), que não entram de novo; 3) valide
    aqui; 4) mostre a quem pediu a prévia (campo etapas) e os avisos, em
    português simples; 5) espere a aprovação explícita; 6) só então use
    cadastrar_etapas.

    Informe titulo (missão nova) ou missao_id (missão existente), nunca os
    dois. Devolve ok, erros, avisos, previa_id e etapas, que repete o que
    será gravado; com titulo, também obs_missao, a observação da missão
    nova, que precisa ser mostrada junto. Se ok for falso, não há
    previa_id: corrija e valide de novo. Qualquer mudança pedida depois
    também exige nova prévia. A prévia vale 1 hora. Avisos não bloqueiam,
    mas precisam ser mostrados.
    Simulador não é cadastrado por aqui.

    Em cada etapa: data (AAAA-MM-DD), dep e arr (HH:MM) em Zulu; o voo não
    atravessa o dia (arr 00:00 é o fim do dia; dividir em duas etapas com
    ROTA na virada). origem e destino em ICAO (4 caracteres) ou ROTA. tvoo:
    minutos entre dep e arr, múltiplo de 5. anv: matrícula. pousos:
    quantidade. tow e carga em kg; comb (consumido) e lub em litros; pax;
    nivel com 3 dígitos. Em branco na ficha: omita (carga em branco: 0).
    sagem: verificada no SAGEM, o sistema oficial em que os voos são
    cadastrados. parte1: conferida com a Parte 1, a folha impressa do
    relatório da aeronave, que é a própria ficha FSPV 01B. As duas ficam
    falsas salvo ordem contrária. obs: observação da etapa.

    tripulantes: trip_id (buscar_tripulante), func e func_bordo (posição a
    bordo). func: pil (piloto), oe (OE-3), mc (mecânico), lm (loadmaster),
    tf (comissário), os (observador SAR), md (médico), ml (mestre de
    lançamento). Posições por func: pil 1P, 2P, IN, AL (O3 é aceita, mas
    lance em oe, mesmo para piloto); oe O3, I3, A3; mc MC, IC, AC; lm LM,
    IG, AG; tf TF, IF, AF; os OS, IS, AS; md MD; ml ML.
    oi_etapas (Ordens de Instrução): esf_aer_id, tipo_missao_id, reg (d
    diurno, n noturno, v NVG) e tvoo; a soma dos tvoo é o tvoo da etapa.
    pqd: tipo (VTC, LV, PREC, LIVRE) e qtd lançada (0: passagem simulada).
    revo: comb_transf (litros). heavy_cds: tipo (heavy, cds), peso (kg),
    dist (metros) e radial (graus) do ponto de impacto; peso 0: simulado,
    com dist e radial 0.

    Faixas aceitas: pousos 0 a 20, tow 52000 a 87000, pax 0 a 84, carga 0 a
    30000, comb 1 a 32767, lub 0 a 99.9 (uma casa decimal). Números sem
    aspas e sem ponto de milhar.
    """
    if versao_regras != regras_atuais()[1]:
        raise ToolError(LEIA_AS_REGRAS)
    if (titulo is None) == (missao_id is None):
        msg = (
            'Informe titulo ou missao_id (só um): titulo cria a missão, '
            'missao_id acrescenta a uma existente'
        )
        raise ToolError(msg)
    if obs is not None and titulo is None:
        raise ToolError('obs só vale com titulo (missão nova)')

    async with contexto('estatistica.etapas', 'create', cadastrar=True) as ctx:
        agora = datetime.now(timezone.utc)
        await ctx.session.execute(
            delete(McpPrevia).where(
                McpPrevia.token_id == ctx.token_id,
                McpPrevia.missao_id.is_(None),
                McpPrevia.expires_at <= agora,
            )
        )

        erros, om, parecida, esforcos, tipos = await _avaliar(
            ctx, etapas, titulo, missao_id
        )
        if not erros:
            recusa = await _erro_so_do_banco(
                ctx, etapas, titulo, obs, missao_id
            )
            erros = [recusa] if recusa else []

        previa = None
        if not erros:
            previa = McpPrevia(
                token_id=ctx.token_id,
                uae=ctx.uae,
                conteudo={
                    'versao_regras': versao_regras,
                    'titulo': titulo,
                    'missao_id': missao_id,
                    'obs': obs,
                    'etapas': [e.model_dump(mode='json') for e in etapas],
                },
                expires_at=agora + VALIDADE_PREVIA,
            )
            ctx.session.add(previa)

        resposta = {
            'ok': previa is not None,
            'erros': erros[:ERROS_POR_PREVIA],
            'avisos': await _avisos(ctx, etapas, titulo, parecida),
            'previa_id': None,
            'etapas': await _para_conferir(ctx, etapas, om, esforcos, tipos),
        }
        if missao_id is None:
            resposta['obs_missao'] = obs
        if len(erros) > ERROS_POR_PREVIA:
            resposta['erros'].append(
                f'Mais {len(erros) - ERROS_POR_PREVIA} erros não mostrados: '
                'corrija estes e valide de novo'
            )
        await ctx.session.commit()
        if previa is not None:
            resposta['previa_id'] = str(previa.id)

    return resposta


async def cadastrar_etapas(
    previa_id: Annotated[
        UUID, Field(description='previa_id devolvido por validar_etapas.')
    ],
) -> dict:
    """Cadastra no sistema as etapas de uma prévia aprovada. GRAVA dados.

    Só chame depois de: ler regras_da_ficha, buscar tripulantes e etapas
    existentes, obter ok em validar_etapas, mostrar a prévia e os avisos a
    quem pediu e receber a aprovação explícita. Sem aprovação, não chame.
    Qualquer mudança no que foi mostrado exige nova prévia.

    Grava exatamente o conteúdo da prévia, com nova validação. Devolve
    missao_id, etapas_ids e ja_cadastrada. Repetir com a mesma previa_id não
    duplica: devolve a mesma missão, com ja_cadastrada verdadeiro. Em caso
    de erro, nada é gravado. Não há edição nem exclusão por aqui.
    """
    async with contexto('estatistica.etapas', 'create', cadastrar=True) as ctx:
        session = ctx.session
        # FOR UPDATE: chamada simultânea com a mesma prévia espera esta
        previa = await session.scalar(
            select(McpPrevia)
            .where(
                McpPrevia.id == previa_id,
                McpPrevia.token_id == ctx.token_id,
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if previa is None:
            msg = 'Prévia não encontrada: valide as etapas novamente'
            raise ToolError(msg)

        conteudo = previa.conteudo
        if previa.missao_id is not None:
            return {
                'missao_id': previa.missao_id,
                'etapas_ids': conteudo['etapas_ids'],
                'ja_cadastrada': True,
            }
        if previa.expires_at <= datetime.now(timezone.utc):
            raise ToolError('Prévia vencida: valide as etapas novamente')
        if conteudo['versao_regras'] != regras_atuais()[1]:
            msg = f'As regras da ficha mudaram. {LEIA_AS_REGRAS} de novo'
            raise ToolError(msg)

        await session.execute(
            select(func.pg_advisory_xact_lock(TRAVA_CADASTRO, 0))
        )
        etapas = [EtapaFicha.model_validate(e) for e in conteudo['etapas']]
        titulo, obs = conteudo['titulo'], conteudo['obs']
        erros, *_ = await _avaliar(ctx, etapas, titulo, conteudo['missao_id'])
        if erros:
            msg = ' | '.join(erros[:ERROS_POR_PREVIA])
            raise ToolError(f'Nada foi gravado. {msg}')

        # Tudo ou nada: missão, etapas, log e a marca na prévia
        try:
            async with session.begin_nested():
                missao_id = conteudo['missao_id']
                if missao_id is None:
                    missao = Missao(titulo=titulo, obs=obs, uae=ctx.uae)
                    session.add(missao)
                    await session.flush()
                    missao_id = missao.id
                ids = await inserir_etapas(session, missao_id, etapas)
                await log_user_action(
                    session,
                    user_id=ctx.user.id,
                    action='create',
                    resource='estatistica.etapas',
                    resource_id=missao_id,
                    after={
                        'origem': 'mcp',
                        'token_id': ctx.token_id,
                        'etapas': [
                            {'id': i, **e}
                            for i, e in zip(
                                ids, conteudo['etapas'], strict=True
                            )
                        ],
                    },
                )
                previa.missao_id = missao_id
                previa.conteudo = {**conteudo, 'etapas_ids': ids}
        except DBAPIError as erro:
            texto = _recusa(erro)
            if texto is None:
                raise
            raise ToolError(f'Nada foi gravado: {texto}') from erro
        await session.commit()

    return {'missao_id': missao_id, 'etapas_ids': ids, 'ja_cadastrada': False}
