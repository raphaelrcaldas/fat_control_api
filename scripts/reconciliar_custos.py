"""Reconciliação do cache de custos de missões e comissionamentos.

Leva o banco do cache v1 (ou de qualquer fórmula anterior) para o formato v2
e confere que o resultado bate com o cálculo. Quatro ações:

- `simular`: calcula tudo em memória e lista o que mudaria, missão a missão
  e comissionamento a comissionamento. Não grava nada.
- `executar`: grava o diário de backup, recalcula TODAS as missões (vivas e
  congeladas) com pernoite e valor vigente, com histórico, e reagrega TODOS
  os comissionamentos (abertos e fechados, sem mudar o `status`). Pede
  confirmação interativa e recusa sobrescrever o arquivo; `--retomar`
  continua uma execução interrompida com o mesmo arquivo.
- `auditar`: confere cada missão e cada agregado com o cálculo do zero.
  Não grava nada.
- `restaurar`: devolve `custos` e `cache_calc` ao `antes` do diário, só onde
  o banco ainda tem o `depois` que o `executar` gravou; o que mudou depois
  vai para `conflitos` (`--forcar-conflitos` sobrescreve). Não apaga as
  linhas de `custo_historico` que o `executar` criou.

Uso (a partir da pasta `api/`):

    uv run python -m scripts.reconciliar_custos simular --saida sim.json
    uv run python -m scripts.reconciliar_custos executar --backup bk.json
    uv run python -m scripts.reconciliar_custos executar --backup bk.json \
        --retomar
    uv run python -m scripts.reconciliar_custos executar --backup bk.json \
        --lote 20
    uv run python -m scripts.reconciliar_custos auditar
    uv run python -m scripts.reconciliar_custos restaurar --backup bk.json

`--lote` (em `executar` e `restaurar`) define quantas missões entram em cada
transação; o padrão é `LOTE_PADRAO`.

Missão sem valor vigente (`sem_referencia`) e missão sem pernoite
(`sem_pernoite`) não são tocadas: ficam como estão e entram no relatório.

Ordem de locks (a mesma do restante do projeto): referências, missões,
militares e comissionamentos. Cada lote de missões confirma a própria
transação; os comissionamentos são reagregados depois, em lotes também.
"""

import argparse
import asyncio
import csv
import json
import os
import sys
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

from pydantic import ValidationError
from sqlalchemy import func, select, update
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from fcontrol_api.models.cegep.comiss import Comissionamento
from fcontrol_api.models.cegep.custos import CustoHistorico
from fcontrol_api.models.cegep.missoes import FragMis, PernoiteFrag, UserFrag
from fcontrol_api.schemas.cegep.custos import (
    CustoFragMisInput,
    CustoPernoiteInput,
    CustoUserFragInput,
)
from fcontrol_api.services.comis import (
    bloquear_comissionamentos,
    calcular_cache_comiss,
    localizar_comiss_por_footprints,
    meta_cumprida,
)
from fcontrol_api.services.custos import (
    avaliar_cache,
    calcular_custos_frag_mis,
    carregar_caches_custo,
    comparar_com_calculo,
)
from fcontrol_api.services.custos.calculo import VERSAO_FORMULA
from fcontrol_api.services.custos.congelamento import missoes_congeladas
from fcontrol_api.services.custos.formato import (
    CacheComissV2,
    CacheMissaoV2,
    q,
)
from fcontrol_api.services.custos.historico import (
    COMBINACAO_ZERO,
    historico_previsto,
    registrar_historico,
    totais_resumo,
)
from fcontrol_api.services.custos.legado import (
    ConversaoInvalida,
    converter_legado,
)
from fcontrol_api.services.custos.referencias import (
    ReferenciasAusentes,
    mensagens_faltas,
    nomes_cidades,
)
from fcontrol_api.services.missao import (
    bloquear_militares,
    bloquear_missoes,
)
from fcontrol_api.settings import Settings

LOTE_PADRAO = 50
ORIGEM = 'formula'
# Instante e origem do cálculo não contam como mudança: sem isto, rodar o
# `executar` duas vezes regravaria todos os caches só por causa da hora.
IGNORADOS_META_MISSAO = frozenset({'calculado_em', 'origem'})
IGNORADOS_COMISS = frozenset({'calculado_em'})
ACOES_CONFIRMADAS = ('executar', 'restaurar')
ACOES_CSV = ('simular', 'auditar')
ERROS_CONVERSAO = (ConversaoInvalida, ValidationError, ArithmeticError)


@dataclass(frozen=True)
class _Missao:
    """Missão e os inputs locais do custo, sem hidratar relações ORM."""

    id: int
    uae: str
    tipo_doc: str
    n_doc: str
    afast: datetime
    regres: datetime
    custos: dict
    frag: CustoFragMisInput
    users: list[CustoUserFragInput]
    pernoites: list[CustoPernoiteInput]
    user_ids: list[int]
    comissionados: list[int]

    def item(self, **extra) -> dict:
        return {
            'missao_id': self.id,
            'uae': self.uae,
            'tipo_doc': self.tipo_doc,
            'n_doc': self.n_doc,
            'afast': self.afast.isoformat(),
            **extra,
        }


async def _carregar_missoes(
    session: AsyncSession, ids: list[int] | None = None
) -> list[_Missao]:
    """Missões por id (todas, sem `ids`), lidas em poucas consultas."""
    query = select(
        FragMis.id,
        FragMis.uae,
        FragMis.tipo_doc,
        FragMis.n_doc,
        FragMis.afast,
        FragMis.regres,
        FragMis.acrec_desloc,
        FragMis.custos,
    ).order_by(FragMis.id)
    query_users = select(
        UserFrag.frag_id, UserFrag.user_id, UserFrag.p_g, UserFrag.sit
    ).order_by(UserFrag.id)
    query_pernoites = select(
        PernoiteFrag.frag_id,
        PernoiteFrag.id,
        PernoiteFrag.data_ini,
        PernoiteFrag.data_fim,
        PernoiteFrag.meia_diaria,
        PernoiteFrag.acrec_desloc,
        PernoiteFrag.cidade_id,
    ).order_by(PernoiteFrag.id)
    if ids is not None:
        query = query.where(FragMis.id.in_(ids))
        query_users = query_users.where(UserFrag.frag_id.in_(ids))
        query_pernoites = query_pernoites.where(PernoiteFrag.frag_id.in_(ids))

    users: dict[int, list] = {}
    for row in await session.execute(query_users):
        users.setdefault(row.frag_id, []).append(row)
    pernoites: dict[int, list] = {}
    for row in await session.execute(query_pernoites):
        pernoites.setdefault(row.frag_id, []).append(row)

    return [
        _Missao(
            id=row.id,
            uae=row.uae,
            tipo_doc=row.tipo_doc,
            n_doc=row.n_doc,
            afast=row.afast,
            regres=row.regres,
            custos=row.custos,
            frag=CustoFragMisInput(
                acrec_desloc=row.acrec_desloc,
                afast=row.afast,
                regres=row.regres,
            ),
            users=[
                CustoUserFragInput(p_g=u.p_g, sit=u.sit)
                for u in users.get(row.id, [])
            ],
            pernoites=[
                CustoPernoiteInput(
                    id=p.id,
                    data_ini=p.data_ini,
                    data_fim=p.data_fim,
                    meia_diaria=p.meia_diaria,
                    acrec_desloc=p.acrec_desloc,
                    cidade_codigo=p.cidade_id,
                )
                for p in pernoites.get(row.id, [])
            ],
            user_ids=sorted({u.user_id for u in users.get(row.id, [])}),
            comissionados=sorted({
                u.user_id for u in users.get(row.id, []) if u.sit == 'c'
            }),
        )
        for row in await session.execute(query)
    ]


def _calcular(missao: _Missao, caches: tuple) -> dict:
    """Cache v2 da missão; levanta `ReferenciasAusentes` sem tarifa."""
    valores_cache, soldos_cache, grupos_pg, grupos_cidade = caches
    return calcular_custos_frag_mis(
        missao.frag,
        missao.users,
        missao.pernoites,
        grupos_pg,
        grupos_cidade,
        valores_cache,
        soldos_cache,
        origem=ORIGEM,
    )


@dataclass
class _Calculo:
    """Resultado do cálculo de um conjunto de missões."""

    frescos: dict[int, dict]
    sem_referencia: list[dict]
    sem_pernoite: list[dict]


async def _calcular_missoes(
    session: AsyncSession, missoes: list[_Missao], caches: tuple
) -> _Calculo:
    calculo = _Calculo({}, [], [])
    faltas: dict[int, ReferenciasAusentes] = {}
    for missao in missoes:
        if not missao.pernoites:
            calculo.sem_pernoite.append(missao.item())
            continue
        try:
            calculo.frescos[missao.id] = _calcular(missao, caches)
        except ReferenciasAusentes as exc:
            faltas[missao.id] = exc
    if faltas:
        nomes = await nomes_cidades(
            [f.cidade_codigo for exc in faltas.values() for f in exc.faltas],
            session,
        )
        por_id = {m.id: m for m in missoes}
        calculo.sem_referencia = [
            por_id[missao_id].item(
                mensagens=mensagens_faltas(exc.faltas, nomes)
            )
            for missao_id, exc in faltas.items()
        ]
    return calculo


def _sem_instante(custos):
    if not isinstance(custos, dict) or not isinstance(
        custos.get('_meta'), dict
    ):
        return custos
    meta = {
        k: v
        for k, v in custos['_meta'].items()
        if k not in IGNORADOS_META_MISSAO
    }
    return {**custos, '_meta': meta}


def _missao_igual(atual: dict, fresco: dict) -> bool:
    return _sem_instante(atual) == _sem_instante(fresco)


def _comiss_igual(atual: dict | None, fresco: dict) -> bool:
    if not isinstance(atual, dict):
        return False
    return {k: v for k, v in atual.items() if k not in IGNORADOS_COMISS} == {
        k: v for k, v in fresco.items() if k not in IGNORADOS_COMISS
    }


def _numero(valor) -> float | int:
    """Número de um campo do agregado antigo; zero se não for número."""
    if isinstance(valor, (int, float)) and not isinstance(valor, bool):
        return valor
    return 0


def _valor_comiss(valor) -> Decimal:
    """Dinheiro de um agregado: texto decimal (v2) ou número (legado);
    zero se não for nenhum dos dois."""
    if not isinstance(valor, str):
        return Decimal(str(_numero(valor)))
    try:
        decimal = Decimal(valor)
    except ArithmeticError:
        return Decimal(0)
    return decimal if decimal.is_finite() else Decimal(0)


async def _travar_lote(session: AsyncSession, ids: list[int]) -> list[_Missao]:
    """Trava e lê um lote de missões, na ordem de locks do projeto.

    Referências e missões, depois militares e, por fim, os comissionamentos
    (abertos ou fechados) que as missões tocam: um fechamento concorrente
    espera o lote confirmar. Os inputs são lidos só depois dos locks.
    """
    await bloquear_missoes(ids, session)
    missoes = await _carregar_missoes(session, ids)
    await bloquear_militares({u for m in missoes for u in m.user_ids}, session)
    comiss_ids = await localizar_comiss_por_footprints(
        [
            (uid, m.uae, m.afast.date(), m.regres.date())
            for m in missoes
            for uid in m.comissionados
        ],
        session,
    )
    await bloquear_comissionamentos(comiss_ids, session)
    return missoes


async def _carregar_comissionamentos(
    session: AsyncSession, ids: list[int] | None = None
) -> list[Comissionamento]:
    query = (
        select(Comissionamento)
        .order_by(Comissionamento.id)
        .execution_options(populate_existing=True)
    )
    if ids is not None:
        query = query.where(Comissionamento.id.in_(ids))
    return list(await session.scalars(query))


def _lotes(ids: list[int], lote: int):
    for ini in range(0, len(ids), lote):
        yield ids[ini : ini + lote]


# ============================================================
# simular
# ============================================================


def _v1_invalida(missao: _Missao) -> dict | None:
    custos = missao.custos
    if not custos or not isinstance(custos, dict) or '_meta' in custos:
        return None
    try:
        converter_legado(custos, missao.frag, missao.users, missao.pernoites)
    except ERROS_CONVERSAO as exc:
        return missao.item(motivo=str(exc))
    return None


def _linhas_missao(
    missao: _Missao, fresco: dict, situacao: str, congelada: bool
) -> list[dict]:
    _, antes = totais_resumo(missao.custos)
    _, depois = totais_resumo(fresco)
    linhas = []
    for chave in sorted(antes.keys() | depois.keys()):
        # Combinação ausente de um lado: campos nulos naquele lado.
        a, d = antes.get(chave, {}), depois.get(chave, {})
        linhas.append(
            missao.item(
                chave=chave,
                antes=a.get('total'),
                depois=d.get('total'),
                diferenca=str(
                    q(Decimal(d.get('total', 0)) - Decimal(a.get('total', 0)))
                ),
                dias_antes=a.get('dias'),
                dias_depois=d.get('dias'),
                diarias_antes=a.get('diarias'),
                diarias_depois=d.get('diarias'),
                situacao_antes=situacao,
                congelada=congelada,
            )
        )
    return linhas


async def simular(session: AsyncSession) -> dict:
    """O que o `executar` faria, sem gravar nada.

    Devolve `missoes` (uma linha por missão e combinação, vivas e
    congeladas, com valor, dias e diárias antes e depois),
    `historico_previsto` (missões que ganhariam linha em
    `custo_historico`: valor, dias ou diárias mudam),
    `comissionamentos` (uma linha por comissionamento, com o agregado antes
    e depois), `fechados_abaixo_da_meta`, `sem_referencia`,
    `sem_pernoite` e `v1_estrutura_invalida`. O agregado "depois" usa os
    caches novos das missões, que não chegam a ser gravados.
    """
    missoes = await _carregar_missoes(session)
    caches = await carregar_caches_custo(session)
    calculo = await _calcular_missoes(session, missoes, caches)
    congeladas = await missoes_congeladas([m.id for m in missoes], session)

    linhas: list[dict] = []
    v1_invalidas: list[dict] = []
    novos: dict[int, dict] = {}
    historico = 0
    for missao in missoes:
        if (invalida := _v1_invalida(missao)) is not None:
            v1_invalidas.append(invalida)
        fresco = calculo.frescos.get(missao.id)
        if fresco is None:
            continue
        # O `executar` não regrava cache que já está em dia.
        if not _missao_igual(missao.custos, fresco):
            novos[missao.id] = fresco
            historico += historico_previsto(missao.custos, fresco)
        congelada = missao.id in congeladas
        situacao = avaliar_cache(
            missao.custos,
            missao.frag,
            missao.users,
            missao.pernoites,
            congelada=congelada,
        ).situacao
        linhas.extend(_linhas_missao(missao, fresco, situacao, congelada))

    comissionamentos: list[dict] = []
    for comiss in await _carregar_comissionamentos(session):
        antes = comiss.cache_calc or {}
        depois = await calcular_cache_comiss(
            comiss, session, custos_missoes=novos
        )
        dias_antes = _numero(antes.get('dias_comp'))
        valor_antes = _valor_comiss(antes.get('vals_comp'))
        comissionamentos.append({
            'comiss_id': comiss.id,
            'uae': comiss.uae,
            'user_id': comiss.user_id,
            'status': comiss.status,
            'valor_antes': str(q(valor_antes)),
            'valor_depois': depois['vals_comp'],
            'dias_antes': dias_antes,
            'dias_depois': depois['dias_comp'],
            'meta_cumprida_antes': meta_cumprida(
                comiss, dias_antes, valor_antes
            ),
            'meta_cumprida_depois': meta_cumprida(
                comiss, depois['dias_comp'], depois['vals_comp']
            ),
        })

    await session.rollback()
    return {
        'missoes': linhas,
        'historico_previsto': historico,
        'comissionamentos': comissionamentos,
        'fechados_abaixo_da_meta': [
            c
            for c in comissionamentos
            if c['status'] == 'fechado' and not c['meta_cumprida_depois']
        ],
        'sem_referencia': calculo.sem_referencia,
        'sem_pernoite': calculo.sem_pernoite,
        'v1_estrutura_invalida': v1_invalidas,
    }


# ============================================================
# diário (backup)
# ============================================================

MSG_EXISTE = (
    '{} já existe; para continuar uma execução interrompida use --retomar '
    'com o mesmo arquivo'
)
MSG_CRIACAO_INVALIDA = (
    '{} já existe e não é um diário de reconciliação válido. Se for o '
    'diário de uma execução que morreu durante a criação dele, nenhuma '
    'escrita no banco chegou a acontecer e ele pode ser apagado; se for '
    'outro arquivo (por exemplo, a saída do simular), escolha outro '
    'caminho em --backup.'
)
MSG_ABERTURA_INVALIDA = (
    '{} não é um diário de reconciliação válido (JSON incompleto ou sem '
    'as chaves esperadas). Confira se é o mesmo arquivo passado em '
    '--backup na execução. Não o apague nem o edite: um diário danificado '
    'ainda guarda os valores anteriores. Se a execução morreu antes de '
    'terminar de criar o diário, nada foi gravado e basta rodar executar '
    'de novo com outro arquivo.'
)
MSG_SEM_LEITURA = (
    '{} já existe e não pôde ser lido ({}); escolha outro caminho em --backup.'
)


def _recusa_arquivo_existente(caminho: Path, rotulo: str) -> str:
    """Mensagem de recusa de um caminho que já existe: orienta a retomar
    quando é um diário válido; senão, explica o que fazer."""
    try:
        _Diario.abrir(caminho)
    except ValueError:
        return MSG_CRIACAO_INVALIDA.format(rotulo)
    except OSError as exc:
        return MSG_SEM_LEITURA.format(rotulo, exc.strerror or exc)
    return MSG_EXISTE.format(rotulo)


def _fsync_pasta(pasta: Path) -> None:
    descritor = os.open(pasta, os.O_RDONLY)
    try:
        os.fsync(descritor)
    finally:
        os.close(descritor)


def _criar_exclusivo(caminho: Path, conteudo: str) -> None:
    """Criação exclusiva (`O_EXCL`) para quando o sistema de arquivos não
    aceita hard link; recusa sobrescrever com `FileExistsError`."""
    descritor = os.open(caminho, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    with os.fdopen(descritor, 'w', encoding='utf-8') as arquivo:
        arquivo.write(conteudo)
        arquivo.flush()
        os.fsync(arquivo.fileno())


def _gravar_duravel(caminho: Path, conteudo: str, *, novo: bool) -> None:
    """`.tmp` + fsync + (`link` exclusivo ou `replace`) + fsync da pasta.

    O arquivo anterior nunca fica pela metade, e `novo=True` recusa
    sobrescrever (`FileExistsError`). Sem hard link no sistema de arquivos
    (`OSError` que não seja `FileExistsError`), cai para `O_CREAT | O_EXCL`.
    """
    temporario = caminho.with_name(caminho.name + '.tmp')
    with temporario.open('w', encoding='utf-8') as arquivo:
        arquivo.write(conteudo)
        arquivo.flush()
        os.fsync(arquivo.fileno())
    if novo:
        try:
            os.link(temporario, caminho)
        except FileExistsError:
            raise
        except OSError:
            _criar_exclusivo(caminho, conteudo)
        finally:
            temporario.unlink()
    else:
        os.replace(temporario, caminho)
    _fsync_pasta(caminho.parent)


class _Diario:
    """Diário por id de `custos` (missão) e `cache_calc` (comissionamento).

    Cada entrada tem `antes` (o primeiro valor visto sob lock; só muda
    enquanto o script ainda não escreveu ou quando um terceiro mexeu no
    valor), `depois` (o que o script gravou; `None` se não gravou) e o
    estado: não escrita -> `pendente` (persistida ANTES do commit do lote)
    -> `escrito` (promovida, com nova persistência, depois que o commit
    retorna). `incerto` marca o id em que a retomada achou um valor que não
    é nem o `antes` nem o `depois`: alguém mexeu, e o `antes` passa a ser
    esse valor, o que o usuário deixou. O arquivo nasce antes de qualquer
    escrita: se o processo morrer, `executar(retomar=True)` continua do
    mesmo arquivo e `restaurar` volta ao estado anterior à primeira
    execução.
    """

    def __init__(self, caminho: Path, dados: dict, metadados: dict):
        self.caminho = caminho
        self.dados = dados
        self.metadados = metadados

    @classmethod
    async def criar(
        cls,
        session: AsyncSession,
        caminho: Path,
        banco: str | None = None,
    ) -> '_Diario':
        if caminho.exists():
            raise FileExistsError(_recusa_arquivo_existente(caminho, caminho))
        dados = {
            'custos': {
                row.id: _entrada(row.custos)
                for row in await session.execute(
                    select(FragMis.id, FragMis.custos).order_by(FragMis.id)
                )
            },
            'cache_calc': {
                row.id: _entrada(row.cache_calc)
                for row in await session.execute(
                    select(
                        Comissionamento.id, Comissionamento.cache_calc
                    ).order_by(Comissionamento.id)
                )
            },
        }
        metadados = {
            'gerado_em': datetime.now(UTC).isoformat(),
            # Relógio do banco: é com ele que `criado_em` do histórico é
            # carimbado.
            'inicio_banco': (
                await session.scalar(select(func.now()))
            ).isoformat(),
            'versao_formula': VERSAO_FORMULA,
        }
        if banco is not None:
            metadados['banco'] = banco
        diario = cls(caminho, dados, metadados)
        diario.persistir(novo=True)
        return diario

    @classmethod
    def abrir(cls, caminho: Path) -> '_Diario':
        try:
            bruto = json.loads(caminho.read_text(encoding='utf-8'))
            dados = {
                tabela: {int(k): v for k, v in bruto[tabela].items()}
                for tabela in TABELAS
            }
            metadados = bruto['metadados']
            for entradas in dados.values():
                for entrada in entradas.values():
                    if not {'antes', 'depois', 'escrito'} <= entrada.keys():
                        raise KeyError('entrada incompleta')
                    for campo in ('pendente', 'incerto'):
                        entrada.setdefault(campo, False)
        except (KeyError, AttributeError, TypeError, ValueError) as exc:
            raise ValueError(MSG_ABERTURA_INVALIDA.format(caminho)) from exc
        return cls(caminho, dados, metadados)

    def persistir(self, *, novo: bool = False) -> None:
        conteudo = json.dumps(
            {
                'metadados': {
                    **self.metadados,
                    'missoes': len(self.dados['custos']),
                    'comissionamentos': len(self.dados['cache_calc']),
                },
                **{
                    tabela: {str(k): v for k, v in entradas.items()}
                    for tabela, entradas in self.dados.items()
                },
            },
            ensure_ascii=False,
        )
        _gravar_duravel(self.caminho, conteudo, novo=novo)

    def conferir(self, tabela: str, lidos: Mapping[int, dict]) -> None:
        """Confere os valores lidos sob lock com o diário.

        Id novo entra. Id sem escrita do script tem o `antes` atualizado
        (edição entre a fotografia e o lock). Id `pendente` ou `escrito`:
        valor == `depois` é o commit que aconteceu (promove); == `antes` é
        escrita que não aconteceu (volta a não escrita); == `depois`
        anterior de uma regravação pendente é a regravação que não
        aconteceu; qualquer outro valor é de terceiro: `incerto`, com o
        `antes` passando a ser o valor observado.
        """
        entradas = self.dados[tabela]
        mudou = False
        for item_id, valor in lidos.items():
            entrada = entradas.get(item_id)
            if entrada is None:
                entradas[item_id] = _entrada(valor)
                mudou = True
            elif not (entrada['pendente'] or entrada['escrito']):
                if entrada['antes'] != valor:
                    entrada['antes'] = valor
                    mudou = True
            else:
                mudou |= _reconciliar_entrada(entrada, valor)
        if mudou:
            self.persistir()

    def marcar(self, tabela: str, escritos: Mapping[int, dict]) -> None:
        """Registra o que o lote vai gravar como `pendente`; chamar ANTES
        do commit."""
        if not escritos:
            return
        for item_id, depois in escritos.items():
            entrada = self.dados[tabela][item_id]
            if entrada['escrito']:
                entrada['depois_anterior'] = entrada['depois']
            entrada['depois'], entrada['pendente'] = depois, True
            entrada['escrito'] = False
        self.persistir()

    def promover(self, tabela: str, ids: Iterable[int]) -> None:
        """Promove `pendente` a `escrito`; chamar DEPOIS do commit."""
        promovidos = False
        for item_id in ids:
            entrada = self.dados[tabela][item_id]
            if entrada['pendente']:
                entrada['pendente'], entrada['escrito'] = False, True
                entrada.pop('depois_anterior', None)
                promovidos = True
        if promovidos:
            self.persistir()


def _reconciliar_entrada(entrada: dict, valor: dict) -> bool:
    """Reconcilia uma entrada `pendente`/`escrito` com o valor sob lock;
    devolve se a entrada mudou."""
    if valor == entrada['depois']:
        if entrada['pendente']:
            entrada['pendente'], entrada['escrito'] = False, True
            entrada.pop('depois_anterior', None)
            return True
        return False
    if valor == entrada['antes']:
        entrada.update(depois=None, pendente=False, escrito=False)
        entrada.pop('depois_anterior', None)
        return True
    if entrada['pendente'] and valor == entrada.get('depois_anterior'):
        entrada.update(depois=valor, pendente=False, escrito=True)
        entrada.pop('depois_anterior')
        return True
    entrada.update(
        antes=valor, depois=None, pendente=False, escrito=False, incerto=True
    )
    entrada.pop('depois_anterior', None)
    return True


TABELAS = ('custos', 'cache_calc')


def _entrada(valor: dict) -> dict:
    return {
        'antes': valor,
        'depois': None,
        'escrito': False,
        'pendente': False,
        'incerto': False,
    }


# ============================================================
# executar
# ============================================================


async def executar(
    session: AsyncSession,
    *,
    backup: Path,
    lote: int = LOTE_PADRAO,
    retomar: bool = False,
    banco: str | None = None,
) -> dict:
    """Recalcula as missões e reagrega os comissionamentos.

    `backup` é o diário (ver `_Diario`), criado antes de qualquer escrita:
    arquivo existente é recusado (`FileExistsError`), a menos que
    `retomar=True`, que continua uma execução interrompida com o MESMO
    arquivo. Missões com pernoite e valor vigente, vivas ou congeladas,
    ganham o cache v2 com origem `formula` e histórico (sem usuário) quando
    valor, dias ou diárias mudam; cache que já está em dia (mesmo conteúdo,
    exceto instante e origem) não é regravado, o que torna a segunda
    execução um no-op. Depois reagrega todos os comissionamentos, abertos e
    fechados, sem mexer no `status`. Cada lote persiste o diário e confirma
    a própria transação; um erro no meio reverte o lote em curso e sai com
    uma nota dizendo quantos lotes foram concluídos e como retomar (também
    em `KeyboardInterrupt` e `asyncio.CancelledError`). `banco`
    (host:porta/nome, sem credenciais) é gravado nos metadados do diário
    novo; o CLI o usa para recusar `--retomar` e `restaurar` contra outro
    banco.

    Devolve `missoes_recalculadas` (gravadas), `missoes_inalteradas`,
    `historico`, `sem_referencia` e `sem_pernoite` (listas, com as
    mensagens de falta), `comissionamentos` (gravados),
    `comissionamentos_inalterados`, `fechados_abaixo_da_meta` (ids),
    `retomada` e `backup`.
    """
    if lote < 1:
        raise ValueError('o lote precisa ser de ao menos uma missão')
    if retomar:
        if not backup.is_file():
            raise FileNotFoundError(f'backup {backup} não encontrado')
        diario = _Diario.abrir(backup)
    else:
        diario = await _Diario.criar(session, backup, banco)

    progresso = {'missoes': 0, 'comissionamentos': 0}
    try:
        resultado = await _executar_lotes(session, diario, lote, progresso)
    except (Exception, KeyboardInterrupt, asyncio.CancelledError) as exc:
        # A nota vem antes do rollback: com a conexão quebrada ele também
        # levanta, e a instrução de retomada não pode se perder.
        exc.add_note(
            f'{progresso["missoes"]} lote(s) de missões e '
            f'{progresso["comissionamentos"]} de comissionamentos concluídos '
            f'antes do erro; para continuar use --retomar com o mesmo '
            f'arquivo ({backup})'
        )
        try:
            await session.rollback()
        except Exception as erro_rollback:
            exc.add_note(f'o rollback também falhou: {erro_rollback!r}')
        raise
    return {**resultado, 'retomada': retomar, 'backup': str(backup)}


async def _executar_lotes(
    session: AsyncSession, diario: _Diario, lote: int, progresso: dict
) -> dict:
    recalculadas = inalteradas = historico = 0
    sem_referencia: list[dict] = []
    sem_pernoite: list[dict] = []
    ids = list(await session.scalars(select(FragMis.id).order_by(FragMis.id)))
    for ids_lote in _lotes(ids, lote):
        missoes = await _travar_lote(session, ids_lote)
        diario.conferir('custos', {m.id: m.custos for m in missoes})
        caches = await carregar_caches_custo(session)
        calculo = await _calcular_missoes(session, missoes, caches)
        sem_referencia += calculo.sem_referencia
        sem_pernoite += calculo.sem_pernoite
        escritas: dict[int, dict] = {}
        for missao in missoes:
            fresco = calculo.frescos.get(missao.id)
            if fresco is None:
                continue
            if _missao_igual(missao.custos, fresco):
                inalteradas += 1
                continue
            await session.execute(
                update(FragMis)
                .where(FragMis.id == missao.id)
                .values(custos=fresco)
            )
            historico += await registrar_historico(
                session,
                missao.id,
                missao.custos,
                fresco,
                ORIGEM,
                None,
                flush=False,
            )
            escritas[missao.id] = fresco
        recalculadas += len(escritas)
        diario.marcar('custos', escritas)
        await session.commit()
        # Conta o lote já confirmado: se a persistência do `promover` falhar,
        # a nota não pode dizer um lote a menos.
        progresso['missoes'] += 1
        diario.promover('custos', escritas)

    gravados = comiss_inalterados = 0
    abaixo_da_meta: list[int] = []
    # Lista de novo: comissionamento criado durante a fase 1 também entra.
    ids = list(
        await session.scalars(
            select(Comissionamento.id).order_by(Comissionamento.id)
        )
    )
    for ids_lote in _lotes(ids, lote):
        await bloquear_comissionamentos(ids_lote, session)
        comissionamentos = await _carregar_comissionamentos(session, ids_lote)
        diario.conferir(
            'cache_calc', {c.id: c.cache_calc for c in comissionamentos}
        )
        escritos: dict[int, dict] = {}
        for comiss in comissionamentos:
            novo = await calcular_cache_comiss(comiss, session)
            if _comiss_igual(comiss.cache_calc, novo):
                comiss_inalterados += 1
            else:
                comiss.cache_calc = novo
                escritos[comiss.id] = novo
            if comiss.status == 'fechado' and not meta_cumprida(
                comiss, novo['dias_comp'], novo['vals_comp']
            ):
                abaixo_da_meta.append(comiss.id)
        gravados += len(escritos)
        diario.marcar('cache_calc', escritos)
        await session.commit()
        progresso['comissionamentos'] += 1
        diario.promover('cache_calc', escritos)

    return {
        'missoes_recalculadas': recalculadas,
        'missoes_inalteradas': inalteradas,
        'historico': historico,
        'sem_referencia': sem_referencia,
        'sem_pernoite': sem_pernoite,
        'comissionamentos': gravados,
        'comissionamentos_inalterados': comiss_inalterados,
        'fechados_abaixo_da_meta': abaixo_da_meta,
    }


# ============================================================
# restaurar
# ============================================================


def _conflito(tipo: str, item_id: int, identificacao: str, status: str):
    return {
        'tipo': tipo,
        'id': item_id,
        'identificacao': identificacao,
        'status': status,
        'forcado': False,
    }


async def restaurar(
    session: AsyncSession,
    *,
    backup: Path,
    lote: int = LOTE_PADRAO,
    forcar_conflitos: bool = False,
) -> dict:
    """Devolve `custos` e `cache_calc` ao `antes` do diário.

    Só ids que o `executar` escreveu (`escrito`), e só quando o valor atual
    no banco é igual ao `depois` do diário. Valor diferente (missão editada
    depois, comissionamento fechado ou alterado depois) NÃO é sobrescrito:
    vai para `conflitos` (`tipo`, `id`, `identificacao`, `status` atual),
    a menos que `forcar_conflitos=True`, que sobrescreve e marca
    `forcado`. Id que não existe mais vai para `ausentes`.

    As linhas de `custo_historico` do recálculo permanecem: o histórico é
    registro do que aconteceu. `historico_formula_desde_o_inicio` conta as
    de origem `formula` criadas desde o início registrado no diário.

    Entrada `incerta` (a retomada achou um valor de terceiro) volta ao
    `antes` atualizado, o que o usuário deixou, nunca ao valor de antes da
    primeira execução; `incertos` lista essas entradas para conferência.
    """
    if lote < 1:
        raise ValueError('o lote precisa ser de ao menos uma missão')
    diario = _Diario.abrir(backup)
    conflitos: list[dict] = []
    ausentes: list[dict] = []

    def decidir(entrada: dict, atual: dict) -> str:
        if atual == entrada['antes']:
            return 'nada'
        if atual in (entrada['depois'], entrada.get('depois_anterior')):
            return 'restaurar'
        return 'forcar' if forcar_conflitos else 'conflito'

    escritos = sorted(
        i
        for i, e in diario.dados['custos'].items()
        if e['escrito'] or e['pendente']
    )
    missoes_restauradas = 0
    for ids in _lotes(escritos, lote):
        missoes = {m.id: m for m in await _travar_lote(session, ids)}
        em_conflito = []
        for missao_id in ids:
            entrada = diario.dados['custos'][missao_id]
            missao = missoes.get(missao_id)
            if missao is None:
                ausentes.append({'tipo': 'missao', 'id': missao_id})
                continue
            decisao = decidir(entrada, missao.custos)
            if decisao == 'nada':
                continue
            if decisao == 'conflito':
                em_conflito.append(missao)
                continue
            await session.execute(
                update(FragMis)
                .where(FragMis.id == missao_id)
                .values(custos=entrada['antes'])
            )
            missoes_restauradas += 1
            if decisao == 'forcar':
                em_conflito.append(missao)
        congeladas = await missoes_congeladas(
            [m.id for m in em_conflito], session
        )
        for missao in em_conflito:
            conflito = _conflito(
                'missao',
                missao.id,
                f'{missao.tipo_doc} {missao.n_doc} ({missao.uae})',
                'congelada' if missao.id in congeladas else 'viva',
            )
            conflito['forcado'] = forcar_conflitos
            conflitos.append(conflito)
        await session.commit()

    escritos = sorted(
        i
        for i, e in diario.dados['cache_calc'].items()
        if e['escrito'] or e['pendente']
    )
    comiss_restaurados = 0
    for ids in _lotes(escritos, lote):
        await bloquear_comissionamentos(ids, session)
        presentes = {
            c.id: c for c in await _carregar_comissionamentos(session, ids)
        }
        for comiss_id in ids:
            entrada = diario.dados['cache_calc'][comiss_id]
            comiss = presentes.get(comiss_id)
            if comiss is None:
                ausentes.append({'tipo': 'comissionamento', 'id': comiss_id})
                continue
            decisao = decidir(entrada, comiss.cache_calc)
            if decisao == 'nada':
                continue
            if decisao != 'conflito':
                comiss.cache_calc = entrada['antes']
                comiss_restaurados += 1
            if decisao != 'restaurar':
                conflito = _conflito(
                    'comissionamento',
                    comiss.id,
                    f'comissionamento {comiss.id} (militar {comiss.user_id}, '
                    f'{comiss.uae})',
                    comiss.status,
                )
                conflito['forcado'] = forcar_conflitos
                conflitos.append(conflito)
        await session.commit()

    inicio = diario.metadados['inicio_banco']
    historico = await session.scalar(
        select(func.count(CustoHistorico.id)).where(
            CustoHistorico.origem == ORIGEM,
            CustoHistorico.criado_em >= datetime.fromisoformat(inicio),
        )
    )
    incertos = [
        {'tipo': tipo, 'id': item_id}
        for tipo, tabela in (
            ('missao', 'custos'),
            ('comissionamento', 'cache_calc'),
        )
        for item_id, e in sorted(diario.dados[tabela].items())
        if e['incerto']
    ]
    return {
        'missoes_restauradas': missoes_restauradas,
        'comissionamentos_restaurados': comiss_restaurados,
        'conflitos': conflitos,
        'ausentes': ausentes,
        'incertos': incertos,
        'historico_formula_desde_o_inicio': historico,
        'inicio_execucao': inicio,
    }


# ============================================================
# auditar
# ============================================================


def _motivos_missao(missao: _Missao, caches: tuple) -> list[str]:
    # Depois do `executar` nenhuma missão fica tolerada em fórmula anterior,
    # nem a congelada: audita-se como viva.
    avaliacao = avaliar_cache(
        missao.custos,
        missao.frag,
        missao.users,
        missao.pernoites,
        congelada=False,
    )
    motivos = []
    if avaliacao.situacao != 'ok':
        motivos.append(f'situação do cache: {avaliacao.situacao}')
    if missao.pernoites and avaliacao.cache is not None:
        try:
            fresco = CacheMissaoV2.model_validate(_calcular(missao, caches))
        except ReferenciasAusentes:
            if motivos:
                motivos.append('sem valor vigente para recalcular')
        else:
            motivos += comparar_com_calculo(avaliacao.cache, fresco)
    return motivos


def _diferencas_comiss(gravado: dict, calculado: dict) -> list[str]:
    campos = sorted((gravado.keys() | calculado.keys()) - IGNORADOS_COMISS)
    return [
        (
            f'{campo}: gravado {gravado.get(campo)}, '
            f'calculado {calculado.get(campo)}'
            if campo != 'contribuicoes'
            else 'contribuicoes: diferem do cálculo'
        )
        for campo in campos
        if gravado.get(campo) != calculado.get(campo)
    ]


async def _motivos_comiss(
    comiss: Comissionamento, session: AsyncSession
) -> list[str]:
    cache = comiss.cache_calc or {}
    try:
        CacheComissV2.model_validate(cache)
    except ArithmeticError as exc:
        # Número fora do alcance do Decimal (ex.: '1E+30') não chega a
        # virar ValidationError; é divergência, não motivo para abortar.
        return [f'cache_calc inválido: {type(exc).__name__}']
    except ValidationError as exc:
        erro = exc.errors()[0]
        local = '.'.join(str(parte) for parte in erro['loc'])
        return [
            f'cache_calc inválido ({exc.error_count()} erro(s)): '
            f'{local or "agregado"}: {erro["msg"]}'
        ]
    calculado = await calcular_cache_comiss(comiss, session)
    return _diferencas_comiss(cache, calculado)


async def auditar(session: AsyncSession) -> list[dict]:
    """Divergências entre o banco e o cálculo; lista vazia é banco limpo.

    Missão: `avaliar_cache` em todas e a comparação completa com o cálculo
    do zero nas que têm pernoite e valor vigente. Comissionamento (aberto ou
    fechado): o `cache_calc` valida no formato v2 e bate com a reagregação
    em memória. Não grava nada.
    """
    divergencias: list[dict] = []
    caches = await carregar_caches_custo(session)
    for missao in await _carregar_missoes(session):
        if motivos := _motivos_missao(missao, caches):
            divergencias.append(missao.item(tipo='missao', motivos=motivos))
    for comiss in await _carregar_comissionamentos(session):
        if motivos := await _motivos_comiss(comiss, session):
            divergencias.append({
                'tipo': 'comissionamento',
                'comiss_id': comiss.id,
                'uae': comiss.uae,
                'user_id': comiss.user_id,
                'status': comiss.status,
                'motivos': motivos,
            })
    return divergencias


# ============================================================
# CLI
# ============================================================


def descrever_banco(url: str) -> str:
    """`host:porta/banco` do `DATABASE_URL`, sem usuário nem senha."""
    parsed = make_url(url)
    host = parsed.host or 'local'
    porta = f':{parsed.port}' if parsed.port else ''
    return f'{host}{porta}/{parsed.database or ""}'


def confirmar(
    acao: str,
    banco: str,
    *,
    sim: bool = False,
    ler: Callable[[str], str] | None = None,
) -> bool:
    """Mostra o banco e pede para digitar o nome da ação em maiúsculas."""
    palavra = acao.upper()
    print(f'Banco: {banco}')
    if sim:
        return True
    resposta = (ler or input)(f'Digite {palavra} para continuar: ')
    return resposta.strip() == palavra


def _lote_positivo(texto: str) -> int:
    try:
        lote = int(texto)
    except ValueError:
        lote = 0
    if lote < 1:
        raise argparse.ArgumentTypeError(
            f'{texto!r} não é um inteiro maior que zero'
        )
    return lote


def criar_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog='python -m scripts.reconciliar_custos',
        description=__doc__.split('\n\n')[0],
    )
    acoes = parser.add_subparsers(dest='acao', required=True)
    ajuda = {
        'simular': 'lista o que o executar mudaria, sem gravar',
        'executar': 'recalcula missões e reagrega comissionamentos',
        'auditar': 'confere o banco com o cálculo, sem gravar',
        'restaurar': 'devolve os caches aos valores do backup',
    }
    for nome, texto in ajuda.items():
        sub = acoes.add_parser(nome, help=texto, description=texto)
        sub.add_argument(
            '--saida',
            type=Path,
            help='arquivo .json (completo) ou .csv (tabelas de simular e '
            'auditar); sem ele, imprime um resumo',
        )
        if nome in ACOES_CONFIRMADAS:
            sub.add_argument(
                '--backup',
                type=Path,
                required=True,
                help='diário JSON do backup (executar o cria ou, com '
                '--retomar, continua; restaurar o lê)',
            )
            sub.add_argument(
                '--sim',
                action='store_true',
                help='pula a confirmação interativa',
            )
            sub.add_argument(
                '--lote',
                type=_lote_positivo,
                default=LOTE_PADRAO,
                help='missões por transação (inteiro maior que zero; '
                f'padrão {LOTE_PADRAO})',
            )
        if nome == 'executar':
            sub.add_argument(
                '--retomar',
                action='store_true',
                help='continua uma execução interrompida, com o MESMO '
                'arquivo de --backup',
            )
        if nome == 'restaurar':
            sub.add_argument(
                '--forcar-conflitos',
                action='store_true',
                help='sobrescreve também o que mudou depois do executar',
            )
    return parser


def _tabelas_csv(acao: str, resultado) -> dict[str, list[dict]]:
    if acao == 'simular':
        return {
            '': resultado['missoes'],
            'comissionamentos': resultado['comissionamentos'],
        }
    return {'': resultado}


def validar_saida(acao: str, caminho: Path) -> None:
    sufixo = caminho.suffix.lower()
    if sufixo not in {'.json', '.csv'}:
        raise ValueError('a saída deve ser um arquivo json ou csv')
    if sufixo == '.csv' and acao not in ACOES_CSV:
        raise ValueError(f'a saída de {acao} só aceita json')


def _celula(valor):
    if isinstance(valor, list):
        return '; '.join(str(v) for v in valor)
    return '' if valor is None else valor


def _gravar_csv(caminho: Path, linhas: list[dict]) -> None:
    colunas = list(dict.fromkeys(chave for linha in linhas for chave in linha))
    with caminho.open('w', encoding='utf-8', newline='') as arquivo:
        escritor = csv.DictWriter(arquivo, fieldnames=colunas)
        escritor.writeheader()
        for linha in linhas:
            escritor.writerow({k: _celula(v) for k, v in linha.items()})


def gravar_saida(acao: str, resultado, caminho: Path) -> None:
    """JSON com o resultado inteiro, ou CSV com as tabelas. No CSV de
    `simular`, os comissionamentos vão para `<nome>-comissionamentos.csv`."""
    validar_saida(acao, caminho)
    if caminho.suffix.lower() == '.json':
        caminho.write_text(
            json.dumps(resultado, ensure_ascii=False, indent=2),
            encoding='utf-8',
        )
        return
    for nome, linhas in _tabelas_csv(acao, resultado).items():
        destino = (
            caminho.with_name(f'{caminho.stem}-{nome}{caminho.suffix}')
            if nome
            else caminho
        )
        _gravar_csv(destino, linhas)


def _mudou_linha(m: dict) -> bool:
    """Linha do `simular` com valor, dias ou diárias diferentes; combinação
    ausente de um lado vale zero, como no histórico."""
    zero = COMBINACAO_ZERO
    return (
        m['diferenca'] != '0.00'
        or (m['dias_antes'] or zero['dias'])
        != (m['dias_depois'] or zero['dias'])
        or (m['diarias_antes'] or zero['diarias'])
        != (m['diarias_depois'] or zero['diarias'])
    )


def _resumo(acao: str, resultado) -> list[str]:
    if acao == 'auditar':
        linhas = [f'Divergências: {len(resultado)}']
        linhas += [
            f'- {d["tipo"]} {d.get("missao_id") or d.get("comiss_id")}: '
            + '; '.join(d['motivos'][:3])
            for d in resultado[:20]
        ]
        if len(resultado) > 20:
            linhas.append(f'- … e mais {len(resultado) - 20}')
        return linhas
    linhas = []
    for chave, valor in resultado.items():
        if isinstance(valor, list):
            linhas.append(f'{chave}: {len(valor)}')
            if chave in {'sem_referencia', 'sem_pernoite'}:
                linhas += [
                    f'  - missão {i["missao_id"]} ({i["tipo_doc"]} '
                    f'{i["n_doc"]}) {"; ".join(i.get("mensagens", []))}'
                    for i in valor[:20]
                ]
            if chave in {'conflitos', 'ausentes', 'incertos'}:
                linhas += [
                    f'  - {i["tipo"]} {i["id"]}'
                    + (
                        f' {i["identificacao"]} (status {i["status"]})'
                        + (' [sobrescrito]' if i['forcado'] else '')
                        if 'identificacao' in i
                        else ''
                    )
                    for i in valor
                ]
            if chave == 'fechados_abaixo_da_meta':
                linhas.append(
                    '  - '
                    + ', '.join(
                        str(c['comiss_id'] if isinstance(c, dict) else c)
                        for c in valor
                    )
                )
        else:
            linhas.append(f'{chave}: {valor}')
    if acao == 'simular':
        mudam = sum(1 for m in resultado['missoes'] if _mudou_linha(m))
        linhas.append(
            f'combinações com diferença de valor, dias ou diárias: {mudam}'
        )
    if acao == 'restaurar':
        linhas.append(
            'As linhas de custo_historico do recálculo permanecem no banco: '
            f'{resultado.get("historico_formula_desde_o_inicio", 0)} têm '
            "origem 'formula' e foram criadas desde "
            f'{resultado.get("inicio_execucao", "o início")}.'
        )
    return linhas


def _erro_de_argumentos(args: argparse.Namespace) -> str | None:
    if args.saida is not None:
        try:
            validar_saida(args.acao, args.saida)
        except ValueError as exc:
            return str(exc)
    backup = getattr(args, 'backup', None)
    if backup is None:
        return None
    if args.acao == 'executar' and not args.retomar:
        if backup.exists():
            return _recusa_arquivo_existente(
                backup, f'o arquivo de backup {backup}'
            )
        if not backup.parent.is_dir():
            return f'a pasta do backup {backup.parent} não existe'
    elif not backup.is_file():
        return f'backup {backup} não encontrado'
    return None


def _imprimir_erro(exc: BaseException) -> None:
    """Mensagem e notas (lotes concluídos, instrução de retomada), uma vez."""
    if getattr(exc, '_impresso', False):
        return
    exc._impresso = True
    if str(exc):
        print(f'erro: {exc}', file=sys.stderr)
    for nota in getattr(exc, '__notes__', []):
        print(nota, file=sys.stderr)


async def _rodar(args: argparse.Namespace, url: str) -> object:
    engine = create_async_engine(url)
    try:
        async with AsyncSession(engine, expire_on_commit=False) as session:
            if args.acao == 'simular':
                return await simular(session)
            if args.acao == 'auditar':
                return await auditar(session)
            if args.acao == 'executar':
                return await executar(
                    session,
                    backup=args.backup,
                    retomar=args.retomar,
                    banco=descrever_banco(url),
                    lote=args.lote,
                )
            return await restaurar(
                session,
                backup=args.backup,
                lote=args.lote,
                forcar_conflitos=args.forcar_conflitos,
            )
    except (KeyboardInterrupt, asyncio.CancelledError) as exc:
        # `asyncio.run` troca o cancelamento do Ctrl+C por KeyboardInterrupt
        # e as notas se perderiam: imprime-as aqui.
        _imprimir_erro(exc)
        raise
    finally:
        await engine.dispose()


def _erro_de_banco(args: argparse.Namespace, banco: str) -> str | None:
    """Diário gerado em outro banco: recusa `restaurar` e `--retomar`."""
    if args.acao != 'restaurar' and not (
        args.acao == 'executar' and args.retomar
    ):
        return None
    try:
        registrado = _Diario.abrir(args.backup).metadados.get('banco')
    except ValueError as exc:
        return str(exc)
    except OSError as exc:
        return (
            f'não foi possível ler o backup {args.backup}: '
            f'{exc.strerror or exc}'
        )
    if registrado is not None and registrado != banco:
        return (
            f'o backup {args.backup} foi gerado no banco {registrado}, mas o '
            f'banco atual é {banco}; use o mesmo DATABASE_URL da execução '
            'original'
        )
    return None


def main(argv: list[str] | None = None) -> int:
    args = criar_parser().parse_args(argv)
    if (erro := _erro_de_argumentos(args)) is not None:
        print(f'erro: {erro}', file=sys.stderr)
        return 2

    settings = Settings()
    url = settings.DATABASE_URL
    if (erro := _erro_de_banco(args, descrever_banco(url))) is not None:
        print(f'erro: {erro}', file=sys.stderr)
        return 2
    banco = f'{descrever_banco(url)} (ENV={settings.ENV})'
    if args.acao in ACOES_CONFIRMADAS:
        if not confirmar(args.acao, banco, sim=args.sim):
            print('Cancelado.')
            return 1
    else:
        print(f'Banco: {banco}')

    try:
        resultado = asyncio.run(_rodar(args, url))
    except KeyboardInterrupt:
        print('Interrompido (Ctrl+C).', file=sys.stderr)
        return 130
    except (Exception, asyncio.CancelledError) as exc:
        _imprimir_erro(exc)
        return 1
    if args.saida is not None:
        gravar_saida(args.acao, resultado, args.saida)
        print(f'Resultado gravado em {args.saida}')
    else:
        print('\n'.join(_resumo(args.acao, resultado)))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
