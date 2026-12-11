"""Testes massivos do cache de custos v2 contra uma cópia do banco dev.

Cinco cenários (equivalência com a v1, deploy completo, tarifas aleatórias,
edição em massa e concorrência sob carga). As rotas são chamadas como
função, com um admin real da base, sem RBAC nem HTTP. Ver `conftest.py`
para o banco e para as variáveis de ambiente.
"""

import asyncio
import csv
import hashlib
import json
import os
import random
import re
import time
import traceback
from collections import Counter, defaultdict
from datetime import date, timedelta
from decimal import Decimal
from functools import partial
from pathlib import Path

import pytest
from pydantic import ValidationError
from sqlalchemy import delete, func, select, update
from sqlalchemy.orm import selectinload

from fcontrol_api.models.cegep.comiss import Comissionamento
from fcontrol_api.models.cegep.custos import CustoHistorico
from fcontrol_api.models.cegep.diarias import DiariaValor
from fcontrol_api.models.cegep.missoes import FragMis, PernoiteFrag, UserFrag
from fcontrol_api.models.shared.posto_grad import Soldo
from fcontrol_api.routers.admin.diarias import (
    create_diaria_valor,
    delete_diaria_valor,
    update_diaria_valor,
)
from fcontrol_api.routers.admin.soldos import (
    create_soldo,
    delete_soldo,
    update_soldo,
)
from fcontrol_api.routers.cegep.comiss import (
    create_cmto,
    delete_cmto,
    update_cmto,
)
from fcontrol_api.routers.cegep.missao import (
    create_or_update_missao,
    delete_fragmis,
)
from fcontrol_api.schemas.cegep.comiss import ComissSchema
from fcontrol_api.schemas.cegep.diaria import (
    DiariaValorCreate,
    DiariaValorUpdate,
)
from fcontrol_api.schemas.cegep.missoes import FragMisSchema
from fcontrol_api.schemas.cegep.soldo import SoldoCreate, SoldoUpdate
from fcontrol_api.services.comis import (
    calcular_cache_comiss,
    localizar_comiss_por_missao,
    meta_cumprida,
)
from fcontrol_api.services.custos import (
    avaliar_cache,
    carregar_caches_custo,
)
from fcontrol_api.services.custos.calculo import ACRESCIMO, VERSAO_FORMULA
from fcontrol_api.services.custos.congelamento import missoes_congeladas
from fcontrol_api.services.custos.formato import q
from fcontrol_api.services.custos.historico import historico_previsto
from fcontrol_api.services.custos.legado import ler_total_v1
from fcontrol_api.services.custos.referencias import (
    ReferenciasAusentes,
    resolver_referencia,
)
from fcontrol_api.services.missao import avaliar_missao, validar_regras_missao
from scripts import reconciliar_custos as rc
from tests.massivo import calculo_v1
from tests.massivo.conftest import ORG, VARIAVEL_ADMIN, chamar

pytestmark = [
    pytest.mark.anyio,
    pytest.mark.skipif(
        not os.environ.get(VARIAVEL_ADMIN),
        reason=f'defina {VARIAVEL_ADMIN} para rodar os testes massivos',
    ),
]

SEMENTE_TARIFAS = 20261012
SEMENTES_CONCORRENCIA = (20261101, 20261102, 20261103)
OPERACOES_TARIFA = 200
VIVAS_AMOSTRADAS = 150
SESSOES_CONCORRENTES = 30


# ============================================================
# utilidades
# ============================================================


def _chave(valor) -> str:
    return hashlib.sha256(
        json.dumps(valor, sort_keys=True, default=str).encode()
    ).hexdigest()


def _sem_instante(cache: dict | None) -> dict | None:
    """`cache_calc` sem `calculado_em`, o único campo que muda sozinho."""
    if not isinstance(cache, dict):
        return cache
    return {k: v for k, v in cache.items() if k != 'calculado_em'}


async def _estado(session) -> dict:
    """Retrato dos JSONB de custo, das tarifas e do histórico."""
    missoes = {
        i: custos
        for i, custos in await session.execute(
            select(FragMis.id, FragMis.custos).order_by(FragMis.id)
        )
    }
    comiss = {
        i: (status, cache)
        for i, status, cache in await session.execute(
            select(
                Comissionamento.id,
                Comissionamento.status,
                Comissionamento.cache_calc,
            ).order_by(Comissionamento.id)
        )
    }
    diarias = [
        tuple(linha)
        for linha in await session.execute(
            select(
                DiariaValor.id,
                DiariaValor.grupo_pg,
                DiariaValor.grupo_cid,
                DiariaValor.valor,
                DiariaValor.data_inicio,
                DiariaValor.data_fim,
            ).order_by(DiariaValor.id)
        )
    ]
    soldos = [
        tuple(linha)
        for linha in await session.execute(
            select(
                Soldo.id,
                Soldo.pg,
                Soldo.valor,
                Soldo.data_inicio,
                Soldo.data_fim,
            ).order_by(Soldo.id)
        )
    ]
    historico = await session.scalar(select(func.count(CustoHistorico.id)))
    return {
        'missoes': missoes,
        'comiss': comiss,
        'diarias': diarias,
        'soldos': soldos,
        'historico': historico,
    }


def _hash_estado(estado: dict) -> str:
    return _chave(estado)


def _gravar_csv(caminho: Path, linhas: list[dict]) -> None:
    colunas = list(dict.fromkeys(c for linha in linhas for c in linha))
    with caminho.open('w', encoding='utf-8', newline='') as arquivo:
        escritor = csv.DictWriter(arquivo, fieldnames=colunas)
        escritor.writeheader()
        escritor.writerows(linhas)


async def _implantar(banco, pasta: Path) -> dict:
    """O deploy da fórmula v2 (`executar`) sobre a cópia."""
    async with banco.sessao() as session:
        return await rc.executar(session, backup=pasta / 'implantacao.json')


async def _auditar(banco) -> list[dict]:
    async with banco.sessao() as session:
        return await rc.auditar(session)


# Único tipo de diferença que a tarifa nova causa numa missão congelada: o
# valor de uma linha por dia (ou o total/subtotal que ela soma). Dias,
# diárias, grupos, combinação ou linha ausente, versão da fórmula, dados da
# missão e estrutura nunca entram aqui.
MOTIVO_DE_VALOR = re.compile(
    r'^(pernoite \d+, \S+: linha \d{2}/\d{2}/\d{4} diverge'
    r'|pernoite \d+, \S+: subtotal gravado \S+, calculado \S+'
    r'|combinação \S+: total gravado \S+, calculado \S+)$'
)


def _so_valor_congelado(
    divergencia: dict, separaveis: set[int], congeladas: set[int]
) -> bool:
    """Missão congelada, de `separaveis` (cujo `custos` não mudou desde o
    retrato anterior à carga), que guarda o valor da tarifa antiga: todos os
    motivos do `auditar` são de valor. Esperado depois de alterar tabela."""
    return (
        divergencia['tipo'] == 'missao'
        and divergencia['missao_id'] in separaveis & congeladas
        and all(MOTIVO_DE_VALOR.match(m) for m in divergencia['motivos'])
    )


async def _auditar_separando(
    banco, separaveis: set[int]
) -> tuple[list[dict], list[dict]]:
    """`auditar` com as divergências esperadas de valor congelado à parte:
    devolve `(esperadas, resto)`; o resto tem de ser vazio. Só se separa
    missão de `separaveis`."""
    async with banco.sessao() as session:
        divergencias = await rc.auditar(session)
        ids = [d['missao_id'] for d in divergencias if d['tipo'] == 'missao']
        congeladas = set(await missoes_congeladas(ids, session))
    esperadas = [
        d
        for d in divergencias
        if _so_valor_congelado(d, separaveis, congeladas)
    ]
    resto = [d for d in divergencias if d not in esperadas]
    return esperadas, resto


def _resumir(divergencias: list[dict]) -> str:
    return '\n'.join(
        f'{d["tipo"]} {d.get("missao_id") or d.get("comiss_id")}: '
        + '; '.join(d['motivos'][:3])
        for d in divergencias[:15]
    )


# ============================================================
# cenário 1: equivalência v1 x v2
# ============================================================

PRIORIDADE_CLASSE = (
    'nao_classificada',
    'dedupe_g',
    'g_sem_acrescimo',
    'C7',
    'M3',
    'falta_referencia',
    'igual',
)


CHAVE_V1 = re.compile(r'^pg_(?P<pg>.+)_sit_(?P<sit>.+)$')


def _dias_repetidos(pernoites) -> Counter:
    """Datas que mais de um pernoite cobre, com quantas vezes sobram."""
    datas = Counter()
    for p in pernoites:
        for i in range((p.data_fim - p.data_ini).days + 1):
            datas[p.data_ini + timedelta(days=i)] += 1
    return Counter({d: n - 1 for d, n in datas.items() if n > 1})


def _dedupe_esperado(pg: str, pernoites, soldos: dict) -> Decimal:
    """Quanto a v1 gravada pagava a mais: cada dia repetido entre pernoites,
    uma gratificação `q(soldo vigente no dia * 0.02)` (negativo: é o que a
    v2 tira)."""
    sobra = Decimal(0)
    for data, extra in _dias_repetidos(pernoites).items():
        ref = resolver_referencia(data, soldos.get(pg, []))
        if ref is not None:
            sobra += extra * q(ref.valor * Decimal('0.02'))
    return -sobra


def _classe_gratificacao(dv: Decimal, pg: str, missao, soldos: dict) -> str:
    # Regra de 2026-09-09 que o cache v1 gravado nunca recebeu: a
    # gratificação não leva o acréscimo de deslocamento da missão.
    if dv == -ACRESCIMO and missao.frag.acrec_desloc:
        return 'g_sem_acrescimo'
    esperado = _dedupe_esperado(pg, missao.pernoites, soldos)
    if esperado != 0 and dv == esperado:
        return 'dedupe_g'
    return 'nao_classificada'


def _classificar(
    base: str,
    sit: str,
    pg: str,
    dv: Decimal,
    dd: int,
    dg: Decimal,
    missao,
    soldos,
) -> str:
    """Classe de uma combinação. Contra o v1 recalculado só cabe `M3`: o
    `master` já corrige C7, o dedupe de `g` e o acréscimo de `g`."""
    if dv == 0 and dd == 0 and dg == 0:
        return 'igual'
    if sit == 'g' and dv == 0:
        return 'M3'
    if base == 'v1_recalculado':
        return 'nao_classificada'
    if sit == 'g':
        return _classe_gratificacao(dv, pg, missao, soldos)
    if dv == 0 and any(p.data_ini == p.data_fim for p in missao.pernoites):
        return 'C7'
    return 'nao_classificada'


def _comparar(
    base: str,
    missao,
    v2: dict,
    v1: dict[str, tuple],
    soldos: dict,
    linhas: list[dict],
) -> list[str]:
    """Compara os totais v2 de uma missão com os da v1 pela UNIÃO das
    combinações dos dois lados: combinação que existe só de um lado é
    `nao_classificada`. `v1` é `{p_g|sit: (valor, dias, diárias)}`."""
    classes = []
    for chave in sorted(v2['totais'].keys() | v1.keys()):
        pg, sit = chave.split('|')
        antigo, novo = v1.get(chave), v2['totais'].get(chave)
        t1, d1, g1 = antigo or (None, None, None)
        t2, d2, g2 = (
            (Decimal(novo['total']), novo['dias'], Decimal(novo['diarias']))
            if novo
            else (None, None, None)
        )
        if antigo is None or novo is None:
            classe = 'nao_classificada'
        else:
            classe = _classificar(
                base, sit, pg, t2 - t1, d2 - d1, g2 - g1, missao, soldos
            )
        classes.append(classe)
        linhas.append(
            missao.item(
                base=base,
                chave=chave,
                v1_total=t1,
                v2_total=t2,
                diferenca=None if antigo is None or novo is None else t2 - t1,
                v1_dias=d1,
                v2_dias=d2,
                v1_diarias=g1,
                v2_diarias=g2,
                classe=classe,
                ausente=(
                    'v1' if antigo is None else 'v2' if novo is None else ''
                ),
            )
        )
    return classes


def _v1_recalculado(v1: dict) -> dict[str, tuple]:
    """Totais por combinação do `calculo_v1`; dias e diárias são os da
    missão, como a v1 os guardava."""
    return {
        f'{c["pg"]}|{c["sit"]}': (
            q(Decimal(str(bloco['total_valor']))),
            v1['total_dias'],
            Decimal(str(v1['total_diarias'])),
        )
        for chave, bloco in v1['totais_pg_sit'].items()
        if (c := CHAVE_V1.match(chave))
    }


def _v1_armazenado(custos: dict) -> dict[str, tuple]:
    return {
        f'{c["pg"]}|{c["sit"]}': ler_total_v1(bloco, custos)
        for chave, bloco in (custos.get('totais_pg_sit') or {}).items()
        if (c := CHAVE_V1.match(chave))
    }


async def test_equivalencia_v1_v2(banco_run, saida, registrar_resumo):
    """A v2 reproduz os totais da v1, e cada diferença cai numa classe
    explicada. Duas referências: o cálculo v1 de `master` refeito agora
    (`calculo_v1`, mesmas tarifas) e o cache v1 que a base guarda. A base
    ainda é v1 e o cenário não grava: o `auditar` vazio é do cenário 2."""
    inicio = time.perf_counter()
    async with banco_run.sessao() as session:
        missoes = await rc._carregar_missoes(session)
        caches = await carregar_caches_custo(session)
    valores, soldos, grupos_pg, grupos_cidade = caches

    linhas: list[dict] = []
    por_missao = {'v1_recalculado': {}, 'v1_armazenado': {}}
    sem_referencia: list[dict] = []
    for m in missoes:
        v1 = calculo_v1.calcular_custos_frag_mis(
            m.frag, m.users, m.pernoites, grupos_pg, grupos_cidade, valores,
            soldos,
        )  # fmt: skip
        try:
            v2 = rc._calcular(m, caches)
        except ReferenciasAusentes as exc:
            for fonte in por_missao.values():
                fonte[m.id] = 'falta_referencia'
            sem_referencia.append({
                'missao_id': m.id,
                'faltas': len(exc.faltas),
                'tipo_doc': m.tipo_doc,
                'n_doc': m.n_doc,
            })
            linhas.append(
                m.item(
                    base='',
                    chave='',
                    classe='falta_referencia',
                    faltas=len(exc.faltas),
                )
            )
            continue

        for base, v1_lido in (
            ('v1_recalculado', _v1_recalculado(v1)),
            ('v1_armazenado', _v1_armazenado(m.custos)),
        ):
            classes = _comparar(base, m, v2, v1_lido, soldos, linhas)
            por_missao[base][m.id] = next(
                (c for c in PRIORIDADE_CLASSE if c in classes), 'igual'
            )

    _gravar_csv(saida / 'equivalencia.csv', linhas)
    resumo = {
        'missoes': len(missoes),
        'sem_referencia': sem_referencia,
        'combinacao_so_de_um_lado': sum(1 for x in linhas if x.get('ausente')),
        'segundos': round(time.perf_counter() - inicio, 1),
    }
    for base, fonte in por_missao.items():
        resumo[base] = {
            'missoes_por_classe': dict(Counter(fonte.values())),
            'combinacoes_por_classe': dict(
                Counter(
                    linha['classe']
                    for linha in linhas
                    if linha['base'] == base
                )
            ),
        }
    registrar_resumo('equivalencia', resumo)
    nao_classificadas = [
        (
            linha['base'],
            linha['missao_id'],
            linha['chave'],
            linha['ausente'] or str(linha['diferenca']),
        )
        for linha in linhas
        if linha['classe'] == 'nao_classificada'
    ]
    assert missoes
    assert not nao_classificadas, nao_classificadas[:20]


# ============================================================
# cenário 2: deploy completo (simular, executar, auditar, restaurar)
# ============================================================


async def _comiss_frescos(session) -> dict[int, tuple]:
    """`{id: (comissionamento, agregado fresco)}` com a reagregação em
    memória do estado atual."""
    return {
        c.id: (c, await calcular_cache_comiss(c, session))
        for c in await rc._carregar_comissionamentos(session)
    }


def _historico_de_valor(linha: CustoHistorico) -> bool:
    antes = linha.totais_antes or {}
    return any(
        Decimal(depois['total'])
        != Decimal(antes.get(chave, {'total': '0.00'})['total'])
        for chave, depois in linha.totais_depois.items()
    )


async def test_deploy_completo(banco_run, saida, registrar_resumo, tmp_path):
    inicio = time.perf_counter()
    async with banco_run.sessao() as session:
        antes = await _estado(session)

    # 1. simular não grava nada
    async with banco_run.sessao() as session:
        sim = await rc.simular(session)
    async with banco_run.sessao() as session:
        assert _hash_estado(await _estado(session)) == _hash_estado(antes)
    rc.gravar_saida('simular', sim, saida / 'deploy-simulado.csv')
    assert not sim['sem_referencia']
    assert not sim['v1_estrutura_invalida']

    # 2. executar
    inicio_executar = time.perf_counter()
    async with banco_run.sessao() as session:
        resultado = await rc.executar(session, backup=tmp_path / 'bk1.json')
    segundos_executar = time.perf_counter() - inicio_executar
    assert not resultado['sem_referencia']
    assert resultado['historico'] == sim['historico_previsto']

    async with banco_run.sessao() as session:
        depois = await _estado(session)
        frescos = await _comiss_frescos(session)
        missoes = await rc._carregar_missoes(session)
        historico = list(
            await session.scalars(
                select(CustoHistorico).order_by(CustoHistorico.id)
            )
        )

    # 2a. o status de nenhum comissionamento mudou, e o `cache_calc` de
    # todos (abertos e fechados) é igual à reagregação fresca
    assert {i: s for i, (s, _) in depois['comiss'].items()} == {
        i: s for i, (s, _) in antes['comiss'].items()
    }
    fora = [
        i
        for i, (_, cache) in depois['comiss'].items()
        if not rc._comiss_igual(cache, frescos[i][1])
    ]
    assert not fora, f'cache_calc diferente da reagregação: {fora[:10]}'

    # 2b. toda mudança de valor, dias ou meta de fechado está no simular
    linhas_sim = {c['comiss_id']: c for c in sim['comissionamentos']}
    assert set(linhas_sim) == set(depois['comiss'])
    fechados_alterados = 0
    for i, (status, cache) in depois['comiss'].items():
        comiss = frescos[i][0]
        linha = linhas_sim[i]
        assert linha['status'] == status
        assert linha['valor_depois'] == cache['vals_comp']
        assert linha['dias_depois'] == cache['dias_comp']
        assert linha['meta_cumprida_depois'] == meta_cumprida(
            comiss, cache['dias_comp'], cache['vals_comp']
        )
        anterior = antes['comiss'][i][1]
        valor_antes = rc._valor_comiss(anterior.get('vals_comp'))
        dias_antes = rc._numero(anterior.get('dias_comp'))
        assert linha['valor_antes'] == str(q(valor_antes))
        assert linha['dias_antes'] == dias_antes
        assert linha['meta_cumprida_antes'] == meta_cumprida(
            comiss, dias_antes, valor_antes
        )
        if status == 'fechado' and (
            q(valor_antes) != Decimal(cache['vals_comp'])
            or dias_antes != cache['dias_comp']
        ):
            fechados_alterados += 1
    abaixo_sim = {c['comiss_id'] for c in sim['fechados_abaixo_da_meta']}
    assert abaixo_sim == set(resultado['fechados_abaixo_da_meta'])
    assert abaixo_sim == {
        i
        for i, linha in linhas_sim.items()
        if linha['status'] == 'fechado' and not linha['meta_cumprida_depois']
    }

    # 2c. toda missão fica `ok`, viva ou congelada
    ids = [m.id for m in missoes]
    async with banco_run.sessao() as session:
        congeladas = set(await missoes_congeladas(ids, session))
    nao_ok = [
        (m.id, av.situacao)
        for m in missoes
        if (
            av := avaliar_cache(
                m.custos, m.frag, m.users, m.pernoites, congelada=False
            )
        ).situacao
        != 'ok'
    ]
    assert not nao_ok, nao_ok[:10]
    assert all(
        c['origem'] == 'formula' for c in (m.custos['_meta'] for m in missoes)
    )

    # 2d. o histórico tem exatamente as missões cujo valor, dias ou
    # diárias mudaram no simular (vivas e congeladas)
    previstas = {
        linha['missao_id']
        for linha in sim['missoes']
        if rc._mudou_linha(linha)
    }
    gravadas = [h.missao_id for h in historico]
    assert len(gravadas) == len(set(gravadas)) == sim['historico_previsto']
    assert set(gravadas) == previstas
    assert all(h.origem == 'formula' and h.user_id is None for h in historico)
    # e o conteúdo de cada linha é o antes e o depois que o `simular` deu
    esperado_antes: dict[int, dict] = {}
    esperado_depois: dict[int, dict] = {}
    for linha in sim['missoes']:
        for lado, destino in (
            ('antes', esperado_antes),
            ('depois', esperado_depois),
        ):
            if linha[lado] is not None:
                destino.setdefault(linha['missao_id'], {})[linha['chave']] = {
                    'total': linha[lado],
                    'dias': linha[f'dias_{lado}'],
                    'diarias': linha[f'diarias_{lado}'],
                }
    for h in historico:
        assert h.totais_antes == esperado_antes[h.missao_id], h.missao_id
        assert h.totais_depois == esperado_depois[h.missao_id], h.missao_id
        assert (h.versao_antes, h.versao_depois) == (1, VERSAO_FORMULA)
    por_valor = sum(_historico_de_valor(h) for h in historico)
    so_dias = len(historico) - por_valor

    # 2e. segunda execução: nada novo no histórico nem nos JSONB
    async with banco_run.sessao() as session:
        segunda = await rc.executar(session, backup=tmp_path / 'bk2.json')
    assert segunda['missoes_recalculadas'] == 0
    assert segunda['comissionamentos'] == 0
    assert segunda['historico'] == 0
    async with banco_run.sessao() as session:
        assert _hash_estado(await _estado(session)) == _hash_estado(depois)

    # 3. auditar sem filtro
    divergencias = await _auditar(banco_run)
    assert not divergencias, _resumir(divergencias)

    # 4. restaurar devolve os JSONB ao estado de antes (E5)
    async with banco_run.sessao() as session:
        volta = await rc.restaurar(session, backup=tmp_path / 'bk1.json')
    assert not volta['conflitos']
    assert not volta['ausentes']
    async with banco_run.sessao() as session:
        restaurado = await _estado(session)
    assert restaurado['missoes'] == antes['missoes']
    assert restaurado['comiss'] == antes['comiss']
    assert restaurado['historico'] == len(historico)

    registrar_resumo(
        'deploy_completo',
        {
            'missoes': len(missoes),
            'congeladas': len(congeladas),
            'comissionamentos': len(depois['comiss']),
            'fechados': sum(
                s == 'fechado' for s, _ in depois['comiss'].values()
            ),
            'historico_previsto': sim['historico_previsto'],
            'historico_gravado': len(historico),
            'historico_por_valor': por_valor,
            'historico_so_dias_ou_diarias': so_dias,
            'missoes_historico': sorted(gravadas),
            'missoes_recalculadas': resultado['missoes_recalculadas'],
            'missoes_inalteradas': resultado['missoes_inalteradas'],
            'comissionamentos_gravados': resultado['comissionamentos'],
            'fechados_com_valor_ou_dias_alterados': fechados_alterados,
            'fechados_abaixo_da_meta': sorted(abaixo_sim),
            'restaurar': {
                'missoes': volta['missoes_restauradas'],
                'comissionamentos': volta['comissionamentos_restaurados'],
            },
            'segundos_executar': round(segundos_executar, 1),
            'segundos': round(time.perf_counter() - inicio, 1),
        },
    )


# ============================================================
# cenário 3: tarifas aleatórias
# ============================================================

# `services.missao.LIMITE_MISSOES_NA_RECUSA`: a recusa lista até 20 missões.
LIMITE_LISTA = 20
FALTA_NOVA = 'A alteração deixaria missões sem valor vigente'
# Recusas conhecidas das rotas de diária e soldo (texto exato do início do
# `detail`). Qualquer outra recusa falha o cenário.
RECUSAS_CONHECIDAS = {
    (400, FALTA_NOVA): '400 falta de valor',
    (400, 'Data fim deve ser maior que data in'): '400 datas inválidas',
    (400, 'O novo valor precisa começar pelo menos dois dias'): (
        '400 início colado na vigência aberta'
    ),
    (400, 'O novo soldo precisa começar pelo menos dois dias'): (
        '400 início colado na vigência aberta'
    ),
    (409, 'Conflito de vigência: o período informado se sobrepõe'): (
        '409 sobreposição de vigência'
    ),
    (409, 'Não é possível deletar: existem missões com'): '409 em uso',
}


def _tipo_da_recusa(resposta, numero: int, rotulo: str) -> str:
    for (status, inicio), tipo in RECUSAS_CONHECIDAS.items():
        if resposta.status == status and (resposta.detail or '').startswith(
            inicio
        ):
            return tipo
    pytest.fail(f'{numero} {rotulo}: {resposta.status} {resposta.detail}')


LINHA_MISSAO = re.compile(
    r'^- (?P<uae>\S+) (?P<tipo>\S+) (?P<n_doc>\S+) '
    r'\((?P<data>\d{2}/\d{2}/\d{4})\): ',
    re.MULTILINE,
)


def _centavos(valor: float) -> Decimal:
    return Decimal(str(round(valor, 2)))


async def _tarifas(session) -> tuple[list, list]:
    diarias = list(
        await session.scalars(select(DiariaValor).order_by(DiariaValor.id))
    )
    soldos = list(await session.scalars(select(Soldo).order_by(Soldo.id)))
    return diarias, soldos


def _chaves_da_tabela(tabela: str) -> tuple[str, ...]:
    return ('grupo_pg', 'grupo_cid') if tabela == 'diaria' else ('pg',)


def _sortear_criacao(rng, tabela, linhas, periodo) -> dict:
    """Vigência nova de uma chave existente. O início sai de depois do
    começo da vigência aberta da chave (senão a rota recusa por início
    colado nela); metade das criações traz `data_fim`, o que deixa um
    vazio depois dela e obriga o recálculo a recusar ou a achar valor."""
    ini, fim = periodo
    base = rng.choice(linhas)
    chaves = {c: getattr(base, c) for c in _chaves_da_tabela(tabela)}
    aberta = next(
        (
            linha
            for linha in linhas
            if linha.data_fim is None
            and all(getattr(linha, c) == v for c, v in chaves.items())
        ),
        None,
    )
    piso = aberta.data_inicio + timedelta(days=1) if aberta else ini
    if rng.random() < 0.1 or piso > fim:
        # Depois da base: dá o que encurtar e excluir sem missão em uso.
        inicio = max(piso, fim) + timedelta(days=rng.randint(30, 400))
    else:
        inicio = piso + timedelta(days=rng.randint(0, (fim - piso).days))
    termino = (
        None
        if rng.random() < 0.5
        else inicio + timedelta(days=rng.randint(20, 300))
    )
    return {
        'tabela': tabela,
        'tipo': 'criar',
        'dados': {
            **chaves,
            'valor': _centavos(rng.uniform(150, 900)),
            'data_inicio': inicio,
            'data_fim': termino,
        },
    }


def _sortear_operacao(rng, diarias, soldos, periodo) -> dict:
    """Uma operação de tabela, com a semente do cenário. `alvo` é a linha
    afetada. Tipos: criar vigência, editar valor, encurtar `data_fim`,
    adiar `data_inicio` (as duas últimas abrem vazio de vigência) e
    excluir."""
    fim = periodo[1]
    while True:
        tabela = rng.choice(['diaria', 'soldo'])
        linhas = diarias if tabela == 'diaria' else soldos
        tipo = rng.choice([
            'criar',
            'criar',
            'criar',
            'editar_valor',
            'encurtar_fim',
            'encurtar_fim',
            'adiar_inicio',
            'adiar_inicio',
            'excluir',
        ])
        if tipo == 'criar':
            return _sortear_criacao(rng, tabela, linhas, periodo)
        alvo = rng.choice(linhas)
        operacao = {'tabela': tabela, 'tipo': tipo, 'alvo': alvo}
        if tipo == 'editar_valor':
            valor = _centavos(float(alvo.valor) * rng.uniform(0.6, 1.5))
            return {**operacao, 'dados': {'valor': valor}}
        if tipo == 'excluir':
            return {**operacao, 'dados': {}}
        limite = alvo.data_fim or (fim + timedelta(days=200))
        folga = (limite - alvo.data_inicio).days
        if folga < 2:
            continue
        deslocamento = timedelta(days=rng.randint(1, folga - 1))
        if tipo == 'encurtar_fim':
            novo = {'data_fim': alvo.data_inicio + deslocamento}
        else:
            novo = {'data_inicio': alvo.data_inicio + deslocamento}
        return {**operacao, 'dados': novo}


async def _executar_operacao(banco, op: dict):
    """Chama a rota de admin que corresponde à operação."""
    admin, tabela, tipo = banco.admin, op['tabela'], op['tipo']
    if tabela == 'diaria':
        if tipo == 'criar':
            return await chamar(
                banco,
                create_diaria_valor,
                data=DiariaValorCreate(**op['dados']),
                current_user=admin,
            )
        if tipo == 'excluir':
            return await chamar(
                banco,
                delete_diaria_valor,
                valor_id=op['alvo'].id,
                current_user=admin,
            )
        return await chamar(
            banco,
            update_diaria_valor,
            valor_id=op['alvo'].id,
            data=DiariaValorUpdate(**op['dados']),
            current_user=admin,
        )
    if tipo == 'criar':
        return await chamar(
            banco,
            create_soldo,
            soldo=SoldoCreate(**op['dados']),
            current_user=admin,
        )
    if tipo == 'excluir':
        return await chamar(
            banco, delete_soldo, soldo_id=op['alvo'].id, current_user=admin
        )
    return await chamar(
        banco,
        update_soldo,
        soldo_id=op['alvo'].id,
        soldo=SoldoUpdate(**op['dados']),
        current_user=admin,
    )


async def _aplicar_por_sql(session, op: dict) -> None:
    """Reproduz por SQL, na transação do chamador, o efeito da operação
    nas tabelas (o que a rota faria antes de recalcular)."""
    modelo = DiariaValor if op['tabela'] == 'diaria' else Soldo
    dados = op['dados']
    if op['tipo'] == 'criar':
        chaves = (
            {'grupo_pg': dados['grupo_pg'], 'grupo_cid': dados['grupo_cid']}
            if op['tabela'] == 'diaria'
            else {'pg': dados['pg']}
        )
        await session.execute(
            update(modelo)
            .where(
                *(getattr(modelo, c) == v for c, v in chaves.items()),
                modelo.data_fim.is_(None),
            )
            .values(data_fim=dados['data_inicio'] - timedelta(days=1))
        )
        session.add(
            modelo(
                **chaves,
                valor=dados['valor'],
                data_inicio=dados['data_inicio'],
                data_fim=dados['data_fim'],
            )
        )
    elif op['tipo'] in {'encurtar_fim', 'adiar_inicio'}:
        await session.execute(
            update(modelo).where(modelo.id == op['alvo'].id).values(**dados)
        )
    else:
        raise AssertionError(f'recusa por falta inesperada: {op["tipo"]}')
    await session.flush()


def _chave_documento(m) -> tuple:
    return (
        m.uae.lower(),
        m.tipo_doc.lower(),
        m.n_doc,
        m.afast.strftime('%d/%m/%Y'),
    )


async def _faltas_vivas(
    session, congeladas: set[int]
) -> tuple[dict[int, set], dict]:
    """Faltas de referência de cada missão viva com pernoite (só as que
    têm alguma) e as missões por id."""
    caches = await carregar_caches_custo(session)
    por_id = {m.id: m for m in await rc._carregar_missoes(session)}
    faltas = {}
    for m in por_id.values():
        if m.id in congeladas or not m.pernoites:
            continue
        try:
            rc._calcular(m, caches)
        except ReferenciasAusentes as exc:
            faltas[m.id] = set(exc.faltas)
    return faltas, por_id


async def _provar_recusa(
    banco, op: dict, detalhe: str, congeladas: set[int], faltas_antes: dict
) -> int:
    """Invariante (b): reaplica a mudança por SQL numa transação desfeita e
    confere que as missões vivas listadas na recusa levantam
    `ReferenciasAusentes` no cálculo direto com falta que não existia, e
    que a lista é completa. Devolve quantas missões ficariam com falta
    nova."""
    listadas = {
        (u.lower(), t.lower(), n, d)
        for u, t, n, d in LINHA_MISSAO.findall(detalhe)
    }
    assert listadas, detalhe
    async with banco.sessao() as session:
        await _aplicar_por_sql(session, op)
        faltas, por_id = await _faltas_vivas(session, congeladas)
        await session.rollback()
    novas = [
        por_id[i] for i, f in faltas.items() if f - faltas_antes.get(i, set())
    ]
    assert novas, 'a recusa não tem missão viva com falta nova por trás'
    chaves = {_chave_documento(m) for m in novas}
    assert listadas <= chaves, (listadas - chaves, detalhe)
    if len(novas) <= LIMITE_LISTA:
        assert listadas == chaves, (listadas ^ chaves, detalhe)
    return len(novas)


def _janela_da_operacao(op: dict, diarias: list, soldos: list) -> tuple:
    """Janela de datas que a rota recalcula (ver `recalcular_custos_missoes`
    nas rotas de diária e soldo)."""
    tabela, tipo, dados = op['tabela'], op['tipo'], op['dados']
    alvo = op.get('alvo')
    if tipo == 'criar':
        linhas = diarias if tabela == 'diaria' else soldos
        chaves = _chaves_da_tabela(tabela)
        aberta = any(
            linha.data_fim is None
            and all(getattr(linha, c) == dados[c] for c in chaves)
            for linha in linhas
        )
        return dados['data_inicio'], None if aberta else dados['data_fim']
    if tabela == 'soldo' and tipo == 'encurtar_fim':
        return dados['data_fim'], alvo.data_fim
    if tabela == 'soldo' and tipo == 'adiar_inicio':
        return alvo.data_inicio, dados['data_inicio']
    return alvo.data_inicio, alvo.data_fim


def _na_janela(missao, janela: tuple) -> bool:
    ini, fim = janela
    return any(
        p.data_fim >= ini and (fim is None or p.data_ini <= fim)
        for p in missao.pernoites
    )


def _conferir_mensagem(
    resposta, faltando_na_janela: list, numero: int
) -> bool:
    """E3: a mensagem de sucesso lista as missões vivas que continuam sem
    valor e estavam na janela. Devolve se havia o que listar."""
    marca = 'Missões que continuam sem valor vigente'
    trecho = (resposta.message or '').partition(marca)[2]
    listadas = {
        (u.lower(), t.lower(), n, d)
        for u, t, n, d in LINHA_MISSAO.findall(trecho)
    }
    esperadas = {_chave_documento(m) for m in faltando_na_janela}
    if not faltando_na_janela:
        assert not trecho, (numero, resposta.message)
        return False
    assert trecho, (numero, 'a mensagem não lista as missões sem valor')
    if len(faltando_na_janela) <= LIMITE_LISTA:
        assert listadas == esperadas, (numero, listadas ^ esperadas)
    else:
        assert listadas <= esperadas
        assert len(listadas) >= LIMITE_LISTA - 1, (numero, listadas)
    return True


async def _criar_falta_preexistente(banco, congeladas: set[int]) -> dict:
    """Encurta por SQL uma vigência aberta, de modo que de 1 a 8 missões
    vivas fiquem sem valor vigente (o `cache` delas segue o gravado). É o
    estado "falta que já existia" de E3."""
    async with banco.sessao() as session:
        abertas = [
            ('diaria', DiariaValor, linha)
            for linha in await session.scalars(
                select(DiariaValor)
                .where(DiariaValor.data_fim.is_(None))
                .order_by(DiariaValor.id)
            )
        ] + [
            ('soldo', Soldo, linha)
            for linha in await session.scalars(
                select(Soldo)
                .where(Soldo.data_fim.is_(None))
                .order_by(Soldo.id)
            )
        ]
    for tabela, modelo, linha in abertas:
        for novo_fim in (
            date(2026, 1, 31),
            date(2026, 4, 30),
            date(2026, 7, 31),
        ):
            async with banco.sessao() as session:
                await session.execute(
                    update(modelo)
                    .where(modelo.id == linha.id)
                    .values(data_fim=novo_fim)
                )
                faltas, por_id = await _faltas_vivas(session, congeladas)
                if 1 <= len(faltas) <= 8:
                    await session.commit()
                    return {
                        'tabela': tabela,
                        'id': linha.id,
                        'novo_fim': novo_fim.isoformat(),
                        'missoes': sorted(faltas),
                    }
                await session.rollback()
    raise AssertionError('nenhuma vigência cria de 1 a 8 faltas')


async def _em_uso(session, op: dict) -> bool:
    """A exclusão é recusada (409) só se há missão no período da linha."""
    alvo = op['alvo']
    sits = ['c', 'd'] if op['tabela'] == 'diaria' else ['g']
    consulta = (
        select(UserFrag.id)
        .join(PernoiteFrag, PernoiteFrag.frag_id == UserFrag.frag_id)
        .where(
            UserFrag.sit.in_(sits),
            PernoiteFrag.data_fim >= alvo.data_inicio,
        )
    )
    if alvo.data_fim is not None:
        consulta = consulta.where(PernoiteFrag.data_ini <= alvo.data_fim)
    return await session.scalar(consulta.limit(1)) is not None


async def _vivas_fora_do_ok(
    banco, congeladas: set[int], sem_valor: set[int]
) -> list[tuple]:
    """Invariante (a): toda missão viva que tem referência confere com o
    cálculo fresco (situação `ok`, sem diferença). As que já estavam sem
    valor (`sem_valor`) ficam como estavam e são conferidas à parte."""
    async with banco.sessao() as session:
        caches = await carregar_caches_custo(session)
        missoes = await rc._carregar_missoes(session)
    return [
        (m.id, motivos[:2])
        for m in missoes
        if m.id not in congeladas
        and m.id not in sem_valor
        and (motivos := rc._motivos_missao(m, caches))
    ]


async def test_tarifas_aleatorias(banco_run, registrar_resumo, tmp_path):
    inicio = time.perf_counter()
    await _implantar(banco_run, tmp_path)
    rng = random.Random(SEMENTE_TARIFAS)
    async with banco_run.sessao() as session:
        ids = list(await session.scalars(select(FragMis.id)))
        congeladas = set(await missoes_congeladas(ids, session))
        periodo = (
            (await session.scalar(select(func.min(FragMis.afast)))).date(),
            (await session.scalar(select(func.max(FragMis.regres)))).date(),
        )
    assert congeladas
    preexistente = await _criar_falta_preexistente(banco_run, congeladas)
    async with banco_run.sessao() as session:
        faltas_antes, _ = await _faltas_vivas(session, congeladas)
    assert set(faltas_antes) == set(preexistente['missoes'])

    contagem = Counter()
    recusas_por_falta = 0
    missoes_sem_valor = 0
    mudancas_com_historico = 0
    mensagens_conferidas = 0
    for numero in range(1, OPERACOES_TARIFA + 1):
        # a cada 25 operações, a auditoria completa; no começo da iteração
        # para valer também quando a operação anterior foi um sucesso
        if numero > 1 and (numero - 1) % 25 == 0:
            _, resto = await _auditar_separando(banco_run, congeladas)
            assert not resto, _resumir(resto)
        async with banco_run.sessao() as session:
            diarias, soldos = await _tarifas(session)
            antes = await _estado(session)
        op = _sortear_operacao(rng, diarias, soldos, periodo)
        resposta = await _executar_operacao(banco_run, op)
        async with banco_run.sessao() as session:
            depois = await _estado(session)
        rotulo = f'{op["tabela"]}/{op["tipo"]}'

        # (c) as congeladas não mudam nunca
        assert all(
            depois['missoes'][i] == antes['missoes'][i] for i in congeladas
        ), f'operação {numero} ({rotulo}) alterou missão congelada'

        if resposta.ok:
            contagem[f'{rotulo}: sucesso'] += 1
            async with banco_run.sessao() as session:
                faltas_depois, por_id = await _faltas_vivas(
                    session, congeladas
                )
            # (a) nenhuma falta nova; a que já existia fica como estava
            for i, faltas in faltas_depois.items():
                assert faltas <= faltas_antes.get(i, set()), (
                    numero,
                    rotulo,
                    i,
                )
                assert depois['missoes'][i] == antes['missoes'][i], (
                    f'operação {numero} ({rotulo}) recalculou a missão {i}, '
                    'que já estava sem valor'
                )
            # (a) toda viva que tem referência segue ok
            fora = await _vivas_fora_do_ok(
                banco_run, congeladas, set(faltas_depois)
            )
            assert not fora, (numero, rotulo, fora[:5])
            # E3: o que continua sem valor na janela aparece na mensagem
            janela = _janela_da_operacao(op, diarias, soldos)
            mensagens_conferidas += _conferir_mensagem(
                resposta,
                [
                    por_id[i]
                    for i in sorted(faltas_depois)
                    if _na_janela(por_id[i], janela)
                ],
                numero,
            )
            # todo comissionamento aberto fica igual ao recálculo fresco
            async with banco_run.sessao() as session:
                abertos = set(
                    await session.scalars(
                        select(Comissionamento.id).where(
                            Comissionamento.status == 'aberto'
                        )
                    )
                )
                fora = await _abertos_desatualizados(session, abertos)
            assert not fora, (numero, rotulo, fora[:5])
            # nenhuma mudança de total sem rastro no histórico
            novos = [
                i
                for i, custos in depois['missoes'].items()
                if custos != antes['missoes'].get(i)
            ]
            esperados = sum(
                historico_previsto(antes['missoes'][i], depois['missoes'][i])
                for i in novos
            )
            assert depois['historico'] - antes['historico'] == esperados, (
                numero,
                rotulo,
            )
            assert all(
                depois['missoes'][i]['_meta']['origem'] == 'tarifa'
                for i in novos
            )
            mudancas_com_historico += esperados
            faltas_antes = faltas_depois
            continue

        # (b) a recusa não altera nada
        assert _hash_estado(depois) == _hash_estado(antes), (
            f'operação {numero} ({rotulo}) recusada '
            f'({resposta.status}) mas alterou a base'
        )
        tipo = _tipo_da_recusa(resposta, numero, rotulo)
        contagem[f'{rotulo}: {tipo}'] += 1
        if tipo == '400 falta de valor':
            recusas_por_falta += 1
            missoes_sem_valor += await _provar_recusa(
                banco_run, op, resposta.detail, congeladas, faltas_antes
            )
        elif tipo == '409 em uso':
            assert op['tipo'] == 'excluir', (numero, rotulo)
            async with banco_run.sessao() as session:
                assert await _em_uso(session, op), (numero, resposta.detail)

    sucessos = sum(v for k, v in contagem.items() if k.endswith('sucesso'))
    esperadas, resto = await _auditar_separando(banco_run, congeladas)
    assert not resto, _resumir(resto)
    registrar_resumo(
        'tarifas_aleatorias',
        {
            'semente': SEMENTE_TARIFAS,
            'operacoes': OPERACOES_TARIFA,
            'sucesso': sucessos,
            'recusadas_400': sum(
                v
                for k, v in contagem.items()
                if k.split(': ')[1].startswith('400')
            ),
            'recusadas_400_por_falta_de_valor': recusas_por_falta,
            'recusadas_409': sum(
                v
                for k, v in contagem.items()
                if k.split(': ')[1].startswith('409')
            ),
            'missoes_com_falta_nova_nas_recusas_provadas': missoes_sem_valor,
            'falta_preexistente': preexistente,
            'sucessos_com_missao_sem_valor_na_mensagem': mensagens_conferidas,
            'missoes_ainda_sem_valor_no_fim': len(faltas_antes),
            'linhas_de_historico_das_tarifas': mudancas_com_historico,
            'por_operacao': dict(sorted(contagem.items())),
            'congeladas': len(congeladas),
            'auditoria_final_valor_congelado_separado': len(esperadas),
            'segundos': round(time.perf_counter() - inicio, 1),
        },
    )
    assert sucessos
    assert recusas_por_falta


# ============================================================
# cenário 4: edição em massa
# ============================================================

SEMENTE_EDICAO = 20261012
VARIACOES = ('meia_diaria', 'acrec_desloc', 'regresso')
MOTIVOS_400 = {
    'Verifique o seguinte conflito': 'conflito de datas com outra missão',
    'Os seguintes militares não estão comissionados': 'sem comissionamento',
    'Os seguintes militares não têm comissionamento cobrindo': (
        'fora do período do comissionamento'
    ),
    'Os seguintes militares têm comissionamento fechado': (
        'comissionamento fechado cobre a missão'
    ),
    'Não há valores vigentes': 'sem valor vigente',
}


async def _payload_da_missao(session, missao_id: int) -> FragMisSchema:
    missao = await session.scalar(
        select(FragMis)
        .options(selectinload(FragMis.users))
        .where(FragMis.id == missao_id)
        .execution_options(populate_existing=True)
    )
    return FragMisSchema.model_validate(missao)


def _variar(payload: FragMisSchema, variacao: str) -> FragMisSchema | None:
    """Aplica a variação a uma cópia; `None` se ela não se aplica. Nunca
    remove pernoite."""
    novo = payload.model_copy(deep=True)
    ultimo = max(novo.pernoites, key=lambda p: (p.data_ini, p.data_fim))
    if variacao == 'meia_diaria':
        ultimo.meia_diaria = not ultimo.meia_diaria
    elif variacao == 'acrec_desloc':
        novo.acrec_desloc = not novo.acrec_desloc
    else:
        # `regresso+1` / `regresso-1`: move o regresso e o fim do último
        # pernoite juntos, para o payload continuar coerente.
        dias = 1 if variacao == 'regresso+1' else -1
        if (ultimo.data_fim + timedelta(days=dias)) < ultimo.data_ini:
            return None
        novo.regres += timedelta(days=dias)
        ultimo.data_fim += timedelta(days=dias)
    try:
        validar_regras_missao(novo, internacional=novo.internacional)
    except Exception:
        return None
    return novo


def _escolher_variacao(rng, payload) -> tuple[str, FragMisSchema]:
    """Variação sorteada; se não se aplica ao payload, tenta as outras e,
    por fim, `acrec_desloc` (sempre válida)."""
    sorteada = rng.choice(['meia_diaria', 'acrec_desloc', 'regresso'])
    if sorteada == 'regresso':
        sorteada = rng.choice(['regresso+1', 'regresso-1'])
    for nome in (
        sorteada,
        'regresso+1',
        'regresso-1',
        'meia_diaria',
        'acrec_desloc',
    ):
        novo = _variar(payload, nome)
        if novo is not None:
            return nome, novo
    raise AssertionError('acrec_desloc sempre é válida')


def _grupo_do_motivo(detalhe: str) -> str | None:
    return next(
        (
            r
            for prefixo, r in MOTIVOS_400.items()
            if detalhe.startswith(prefixo)
        ),
        None,
    )


async def _comiss_abertos_afetados(session, payload) -> set[int]:
    ids = set()
    for u in payload.users:
        if u.sit == 'c':
            ids.update(
                await localizar_comiss_por_missao(
                    u.user_id,
                    payload.afast.date(),
                    payload.regres.date(),
                    session,
                    ORG,
                )
            )
    if not ids:
        return set()
    return set(
        await session.scalars(
            select(Comissionamento.id).where(
                Comissionamento.id.in_(ids), Comissionamento.status == 'aberto'
            )
        )
    )


async def _abertos_desatualizados(session, ids: set[int]) -> list[int]:
    """Comissionamentos abertos cujo `cache_calc` difere do recálculo em
    memória."""
    fora = []
    for comiss in await rc._carregar_comissionamentos(session, sorted(ids)):
        fresco = await calcular_cache_comiss(comiss, session)
        if not rc._comiss_igual(comiss.cache_calc, fresco):
            fora.append(comiss.id)
    return fora


async def test_edicao_em_massa(banco_run, registrar_resumo, tmp_path):
    inicio = time.perf_counter()
    await _implantar(banco_run, tmp_path)
    rng = random.Random(SEMENTE_EDICAO)
    async with banco_run.sessao() as session:
        ids = list(
            await session.scalars(select(FragMis.id).order_by(FragMis.id))
        )
        congeladas = sorted(await missoes_congeladas(ids, session))
        antes = await _estado(session)
    vivas = [i for i in ids if i not in set(congeladas)]
    # A base dev tem menos vivas que a amostra: entram todas e as que
    # faltam para fechar a conta são editadas uma segunda vez.
    amostra = rng.sample(vivas, min(VIVAS_AMOSTRADAS, len(vivas)))
    amostra += rng.choices(vivas, k=VIVAS_AMOSTRADAS - len(amostra))

    # congeladas: 409 em qualquer variação, e a base não muda
    resultados = Counter()
    for missao_id in congeladas:
        async with banco_run.sessao() as session:
            payload = await _payload_da_missao(session, missao_id)
        nome, novo = _escolher_variacao(rng, payload)
        resposta = await chamar(
            banco_run,
            create_or_update_missao,
            payload=novo,
            current_user=banco_run.admin,
            active_org=ORG,
        )
        assert resposta.status == 409, (missao_id, nome, resposta)
        assert resposta.detail.startswith(
            'Missão vinculada a comissionamento fechado ('
        ), (missao_id, resposta.detail)
        resultados[f'congelada/{nome}: 409'] += 1
    async with banco_run.sessao() as session:
        assert _hash_estado(await _estado(session)) == _hash_estado(antes)

    # vivas: 200, ou 400 com motivo de negócio
    sucessos = 0
    recusas = Counter()
    for missao_id in amostra:
        async with banco_run.sessao() as session:
            payload = await _payload_da_missao(session, missao_id)
            afetados = await _comiss_abertos_afetados(session, payload)
        nome, novo = _escolher_variacao(rng, payload)
        resposta = await chamar(
            banco_run,
            create_or_update_missao,
            payload=novo,
            current_user=banco_run.admin,
            active_org=ORG,
        )
        if resposta.status == 400:
            motivo = _grupo_do_motivo(resposta.detail)
            assert motivo, (missao_id, nome, resposta.detail)
            recusas[motivo] += 1
            resultados[f'viva/{nome}: 400 {motivo}'] += 1
            continue
        assert resposta.ok, (missao_id, nome, resposta)
        sucessos += 1
        resultados[f'viva/{nome}: 200'] += 1
        async with banco_run.sessao() as session:
            missao = await session.scalar(
                select(FragMis)
                .options(selectinload(FragMis.users))
                .where(FragMis.id == missao_id)
                .execution_options(populate_existing=True)
            )
            avaliacao = await avaliar_missao(missao, session)
            assert avaliacao.situacao == 'ok', (missao_id, nome, avaliacao)
            afetados |= await _comiss_abertos_afetados(session, novo)
            fora = await _abertos_desatualizados(session, afetados)
            assert not fora, (missao_id, nome, fora)

    # E10: não existe missão sem pernoite, e a recusa não altera a base
    async with banco_run.sessao() as session:
        payload = await _payload_da_missao(session, amostra[0])
        antes_recusa = _hash_estado(await _estado(session))
    resposta = await chamar(
        banco_run,
        create_or_update_missao,
        payload=payload.model_copy(update={'pernoites': []}),
        current_user=banco_run.admin,
        active_org=ORG,
    )
    assert resposta.status == 400, resposta
    assert '- A missão precisa de ao menos um pernoite' in resposta.detail
    async with banco_run.sessao() as session:
        assert _hash_estado(await _estado(session)) == antes_recusa

    divergencias = await _auditar(banco_run)
    assert not divergencias, _resumir(divergencias)
    registrar_resumo(
        'edicao_em_massa',
        {
            'semente': SEMENTE_EDICAO,
            'congeladas_409': len(congeladas),
            'vivas_na_base': len(vivas),
            'vivas_amostradas': len(amostra),
            'vivas_editadas_duas_vezes': len(amostra) - len(set(amostra)),
            'vivas_200': sucessos,
            'vivas_400_por_motivo': dict(recusas),
            'por_variacao': dict(sorted(resultados.items())),
            'segundos': round(time.perf_counter() - inicio, 1),
        },
    )
    assert sucessos


# ============================================================
# cenário 5: concorrência sob carga
# ============================================================

# Recusas esperadas sob concorrência (início do `detail`); qualquer outra
# mensagem falha o cenário. Nas de fechamento, cada linha `- ...` também tem
# de ser uma destas: um `- Missão ...: custo ...` seria cache velho.
RECUSAS_400 = (
    'Não há missões vinculadas para fechar',
    'Os seguintes militares não estão comissionados',
    'Os seguintes militares não têm comissionamento cobrindo',
    'Os seguintes militares têm comissionamento fechado',
    'Verifique o seguinte conflito',
    'Já existe um comissionamento aberto',
    'Comissionamento em conflito de datas',
    'As seguintes missões ficarão fora do escopo',
)
LINHAS_400_FECHAMENTO = (
    '- Data de fechamento deve ser',
    '- Completude está em',
)
RECUSAS_409 = (
    re.compile(r'^Missão vinculada a comissionamento fechado \('),
    re.compile(r'^Missão .+ vinculada ao comissionamento fechado \('),
    re.compile(r'^Comissionamento fechado: reabra para alterar'),
    re.compile(r'^Os comissionamentos afetados mudaram durante a gravação'),
    re.compile(r'^As missões foram alteradas\.'),
    re.compile(r'^Os participantes foram alterados\.'),
)
ROTULOS_DE_MISSAO = {'edição de missão', 'excluir missão'}


def _recusa_conhecida(
    rotulo: str, resposta, alvo: int | None, apagaveis: set[int]
) -> bool:
    detalhe = resposta.detail or ''
    if resposta.status == 404:
        # Corrida legítima: a missão foi apagada por outra operação da carga.
        return (
            rotulo in ROTULOS_DE_MISSAO
            and detalhe == 'Missão não encontrada'
            and alvo in apagaveis
        )
    if resposta.status == 409:
        return any(r.match(detalhe) for r in RECUSAS_409)
    if resposta.status != 400:
        return False
    if detalhe.startswith(LINHAS_400_FECHAMENTO):
        return all(
            linha.startswith(LINHAS_400_FECHAMENTO)
            for linha in detalhe.splitlines()
        )
    return detalhe.startswith(RECUSAS_400)


def _missoes_do_comiss(comiss, missoes) -> list:
    """Missões do período do comissionamento com o titular como `c`."""
    return [
        m
        for m in missoes
        if m.uae == comiss.uae
        and comiss.user_id in m.comissionados
        and comiss.data_ab <= m.afast.date()
        and m.regres.date() <= comiss.data_fc
    ]


def _payload_comiss(comiss, **mudancas) -> ComissSchema:
    return ComissSchema.model_validate(comiss).model_copy(update=mudancas)


def _regravavel(comiss) -> bool:
    """O contrato de escrita aceita os dados do comissionamento (registros
    legados com três casas decimais nas ajudas não passam por ele)."""
    try:
        ComissSchema.model_validate(comiss)
    except ValidationError:
        return False
    return True


def _fechavel(comiss, missoes) -> bool:
    """Cumpre a meta e o fechamento cai no regresso da última missão: um
    fechamento sem concorrência passaria na validação."""
    cache = comiss.cache_calc
    do_periodo = _missoes_do_comiss(comiss, missoes)
    return bool(do_periodo) and (
        meta_cumprida(comiss, cache['dias_comp'], cache['vals_comp'])
        and comiss.data_fc == max(m.regres.date() for m in do_periodo)
    )


async def _planejar_concorrencia(banco, rng) -> tuple[list, dict, set, dict]:
    """Prepara a base (sequencial) e devolve as 30 operações simultâneas
    com a descrição do que foi montado.

    Escolhe militares "quentes" (com comissionamento aberto e missões
    vivas), reabre comissionamentos fechados para fechá-los durante a
    carga, apaga por SQL comissionamentos fechados para recriá-los já
    fechados durante a carga. Os alvos saem da semente e se cruzam de
    propósito: as edições miram missões dos comissionamentos que serão
    fechados, reabertos ou excluídos, e das missões que serão excluídas. A
    exclusão de missão nunca mira a de outra exclusão, e comissionamento
    excluído nunca é também alvo de PUT, fechamento ou reabertura."""
    async with banco.sessao() as session:
        missoes = await rc._carregar_missoes(session)
        cong_pre = await missoes_congeladas([m.id for m in missoes], session)
        comiss = await rc._carregar_comissionamentos(session)
        diarias = list(
            await session.scalars(select(DiariaValor).order_by(DiariaValor.id))
        )
    abertos = {c.user_id: c for c in comiss if c.status == 'aberto'}
    fechaveis = [
        c
        for c in comiss
        if c.status == 'fechado'
        and c.user_id not in abertos
        and _regravavel(c)
        and _fechavel(c, missoes)
    ]
    rng.shuffle(fechaveis)

    def so_dele(c) -> bool:
        """Todas as missões do período congeladas só por este fechado:
        reabri-lo as descongela, e a edição concorrente tem chance real."""
        return all(
            cong_pre.get(m.id) == [c.id]
            for m in _missoes_do_comiss(c, missoes)
        )

    # os que descongelam de verdade vêm primeiro
    fechaveis.sort(key=lambda c: not so_dele(c))
    usados: set[int] = set()

    def separar(quantos: int) -> list:
        escolhidos = []
        for c in list(fechaveis):
            if len(escolhidos) == quantos:
                break
            if c.user_id not in usados:
                usados.add(c.user_id)
                escolhidos.append(c)
                fechaveis.remove(c)
        return escolhidos

    para_fechar = separar(3)
    para_reabrir = separar(3)
    para_criar = separar(2)

    # setup: reabre os que serão fechados na carga
    for c in para_fechar:
        resposta = await chamar(
            banco,
            update_cmto,
            comiss_id=c.id,
            current_user=banco.admin,
            active_org=ORG,
            comiss=_payload_comiss(c, status='aberto'),
        )
        assert resposta.ok, (c.id, resposta)
    # setup: apaga por SQL os que serão recriados já fechados
    payloads_criar = [_payload_comiss(c, id=None) for c in para_criar]
    async with banco.sessao() as session:
        await session.execute(
            delete(Comissionamento).where(
                Comissionamento.id.in_([c.id for c in para_criar])
            )
        )
        await session.commit()

    async with banco.sessao() as session:
        missoes = await rc._carregar_missoes(session)
        congeladas = set(
            await missoes_congeladas([m.id for m in missoes], session)
        )
    por_id = {m.id: m for m in missoes}
    vivas = {m.id for m in missoes if m.id not in congeladas}

    # militares quentes (sorteados): comissionamento aberto e missões vivas
    pool_usuarios = {c.user_id for c in para_fechar + para_reabrir}
    candidatos = [
        u
        for u in sorted(abertos)
        if u not in usados
        and _regravavel(abertos[u])
        and any(u in m.comissionados and m.id in vivas for m in missoes)
    ]
    quentes = rng.sample(candidatos, min(3, len(candidatos)))
    ocupados = set(quentes) | pool_usuarios | usados

    # comissionamentos a excluir (sorteados): um cujas missões estão todas
    # vivas (a exclusão tem chance real de dar certo) e outro qualquer, que
    # pode esbarrar na regra de missão congelada por outro (E8)
    possiveis = [
        c
        for c in sorted(abertos.values(), key=lambda c: c.id)
        if c.user_id not in ocupados and _missoes_do_comiss(c, missoes)
    ]
    rng.shuffle(possiveis)
    limpos = [
        c
        for c in possiveis
        if all(m.id in vivas for m in _missoes_do_comiss(c, missoes))
    ]
    para_excluir = (
        limpos[:1] + [c for c in possiveis if c not in limpos[:1]][:1]
    )
    do_excluido: set[int] = set()
    for c in para_excluir:
        do_excluido |= {m.id for m in _missoes_do_comiss(c, missoes)}

    # missões a excluir: uma do período de cada comissionamento recriado
    # (nunca a última) e duas quaisquer, sem tocar umas nas outras
    apagar_missoes = []
    for c in payloads_criar[:2]:
        no_periodo = [
            m
            for m in missoes
            if c.user_id in m.comissionados
            and c.data_ab <= m.afast.date()
            and m.regres.date() <= c.data_fc
        ]
        ultima = max(no_periodo, key=lambda m: m.regres)
        candidatas = [
            m.id
            for m in no_periodo
            if m.id in vivas and m.id != ultima.id and m.id not in do_excluido
        ]
        if candidatas:
            apagar_missoes.append(rng.choice(candidatas))
    livres = [
        i
        for i in sorted(vivas - do_excluido - set(apagar_missoes))
        if not set(por_id[i].user_ids) & set(quentes)
        and not set(por_id[i].user_ids) & {c.user_id for c in para_excluir}
    ]
    apagar_missoes += rng.sample(livres, min(2, len(livres)))
    # missões que podem sumir durante a carga: um 404 nelas é corrida legítima
    apagaveis = set(apagar_missoes) | do_excluido

    # Poucos alvos de edição, de propósito: eles colidem entre si, com o
    # fechamento, a reabertura, a exclusão de comissionamento e a de missão.
    # As missões da reabertura estão congeladas só por ela: a edição dá 409
    # ou 200 conforme a reabertura chegar antes.
    quentes_missoes = sorted(
        m.id
        for m in missoes
        if m.id in vivas and set(m.user_ids) & set(quentes)
    )
    alvos = rng.sample(quentes_missoes, min(4, len(quentes_missoes)))
    for c in para_fechar:
        alvos += [
            m.id for m in _missoes_do_comiss(c, missoes) if m.id in vivas
        ][:2]
    for c in para_reabrir:
        alvos += [
            m.id
            for m in _missoes_do_comiss(c, missoes)
            if cong_pre.get(m.id) == [c.id]
        ][:1]
    for c in para_excluir:
        alvos += [
            m.id for m in _missoes_do_comiss(c, missoes) if m.id in vivas
        ][:2]
    alvos += apagar_missoes[:2]
    alvos = sorted(set(alvos))

    ops: list[tuple[str, partial, int | None]] = []

    def acrescentar(rotulo, rota, alvo=None, **kwargs):
        ops.append((rotulo, partial(chamar, banco, rota, **kwargs), alvo))

    for c in para_fechar:
        acrescentar(
            'fechar comissionamento',
            update_cmto,
            comiss_id=c.id,
            current_user=banco.admin,
            active_org=ORG,
            comiss=_payload_comiss(c, status='fechado'),
        )
    for c in para_reabrir:
        acrescentar(
            'reabrir comissionamento',
            update_cmto,
            comiss_id=c.id,
            current_user=banco.admin,
            active_org=ORG,
            comiss=_payload_comiss(c, status='aberto'),
        )
    for payload in payloads_criar:
        acrescentar(
            'criar comissionamento fechado',
            create_cmto,
            current_user=banco.admin,
            active_org=ORG,
            comiss=payload,
        )
    for c in para_excluir:
        acrescentar(
            'excluir comissionamento',
            delete_cmto,
            comiss_id=c.id,
            current_user=banco.admin,
            active_org=ORG,
            confirm=True,
        )
    for missao_id in apagar_missoes:
        acrescentar(
            'excluir missão',
            delete_fragmis,
            alvo=missao_id,
            id=missao_id,
            current_user=banco.admin,
            active_org=ORG,
        )
    for u in quentes:
        acrescentar(
            'PUT comissionamento aberto',
            update_cmto,
            comiss_id=abertos[u].id,
            current_user=banco.admin,
            active_org=ORG,
            comiss=_payload_comiss(abertos[u], doc_enc=f'massivo-{u}'),
        )
    # Duas das três edições de diária miram vigências que as missões dos
    # fechamentos usam: a tarifa e o fechamento disputam as mesmas missões.
    usadas = sorted({
        linha['ref']['id']
        for c in para_fechar
        for m in _missoes_do_comiss(c, missoes)
        for pernoite in m.custos.get('pernoites', {}).values()
        for comb in pernoite['combinacoes'].values()
        for linha in comb['linhas'] or []
        if linha['ref'] and linha['ref']['tabela'] == 'diaria'
    })
    por_id_diaria = {d.id: d for d in diarias}
    escolhidas = [
        por_id_diaria[i]
        for i in rng.sample(usadas, min(2, len(usadas)))
        if i in por_id_diaria
    ]
    pool_diarias = [d for d in diarias if d.data_fim is None] or diarias
    escolhidas += rng.sample(pool_diarias, 3 - len(escolhidas))
    # todo valor que cada vigência de diária tem em algum instante da carga
    versoes = {d.id: {Decimal(d.valor)} for d in diarias}
    for diaria in escolhidas:
        novo_valor = _centavos(float(diaria.valor) * rng.uniform(0.9, 1.1))
        versoes[diaria.id].add(novo_valor)
        acrescentar(
            'valor de diária',
            update_diaria_valor,
            valor_id=diaria.id,
            current_user=banco.admin,
            data=DiariaValorUpdate(valor=novo_valor),
        )
    # o restante são edições de missões que compartilham militares
    while len(ops) < SESSOES_CONCORRENTES and alvos:
        missao_id = rng.choice(alvos)
        async with banco.sessao() as session:
            payload = await _payload_da_missao(session, missao_id)
        variacao = rng.choice(['meia_diaria', 'acrec_desloc'])
        novo = _variar(payload, variacao) or _variar(payload, 'acrec_desloc')
        if novo is None:
            # Missão legada que já não passa nas regras de hoje.
            alvos.remove(missao_id)
            continue
        acrescentar(
            'edição de missão',
            create_or_update_missao,
            alvo=missao_id,
            payload=novo,
            current_user=banco.admin,
            active_org=ORG,
        )
    descricao = {
        'quentes': quentes,
        'fechar': [c.id for c in para_fechar],
        'reabrir': [c.id for c in para_reabrir],
        'criar_fechado_de': [c.id for c in para_criar],
        'excluir_comissionamento': [c.id for c in para_excluir],
        'excluir_missao': apagar_missoes,
        'missoes_quentes': len(quentes_missoes),
        'alvos_de_edicao': alvos,
        'missoes_que_podem_sumir': sorted(apagaveis),
        'diarias_editadas': [d.id for d in escolhidas],
        'diarias_usadas_pelos_fechamentos': len(usadas),
    }
    return ops, descricao, apagaveis, versoes


async def _disparar(ops: list, rng) -> list:
    """Todas as operações largam juntas, cada uma com a sessão dela. As que
    não são edição de tarifa esperam um atraso sorteado (até 0,3 s; os
    fechamentos, de 0,3 a 1,5 s), para as ordens de chegada variarem: sem
    isso o fechamento, que é leve e não pega o lock de referências, sempre
    vence a edição de diária, que espera os escritores em curso."""
    largada = asyncio.Event()
    atrasos = [
        0
        if rotulo == 'valor de diária'
        else rng.uniform(0.3, 1.5)
        if rotulo == 'fechar comissionamento'
        else rng.uniform(0, 0.3)
        for rotulo, _, _ in ops
    ]

    async def correr(operacao, atraso):
        await largada.wait()
        await asyncio.sleep(atraso)
        return await operacao()

    tarefas = [
        asyncio.create_task(correr(op, atraso))
        for (_, op, _), atraso in zip(ops, atrasos, strict=True)
    ]
    await asyncio.sleep(0.5)
    largada.set()
    return await asyncio.gather(*tarefas, return_exceptions=True)


def _usa_so_valores_da_carga(custos: dict, versoes: dict) -> bool:
    """Toda linha de diária do cache tem `ref` e `base` que a vigência
    citada teve em algum instante da carga."""
    linhas = [
        linha
        for pernoite in custos['pernoites'].values()
        for comb in pernoite['combinacoes'].values()
        for linha in comb['linhas'] or []
        if linha['ref'] and linha['ref']['tabela'] == 'diaria'
    ]
    return all(
        Decimal(linha['base']) in versoes.get(linha['ref']['id'], set())
        for linha in linhas
    )


async def _conferir_fechados(banco) -> int:
    """E6: o `cache_calc` de todo fechado é a soma das contribuições das
    missões dele, e cada contribuição é o total gravado na missão."""
    async with banco.sessao() as session:
        comiss = await rc._carregar_comissionamentos(session)
        missoes = await rc._carregar_missoes(session)
        postos = {
            (frag_id, user_id): p_g
            for frag_id, user_id, p_g in await session.execute(
                select(UserFrag.frag_id, UserFrag.user_id, UserFrag.p_g).where(
                    UserFrag.sit == 'c'
                )
            )
        }
    fechados = [c for c in comiss if c.status == 'fechado']
    for c in fechados:
        cache = c.cache_calc
        esperadas = {m.id: m for m in _missoes_do_comiss(c, missoes)}
        contribuicoes = {x['missao_id']: x for x in cache['contribuicoes']}
        assert set(contribuicoes) == set(esperadas), (c.id, 'missões')
        assert sum(Decimal(x['valor']) for x in contribuicoes.values()) == (
            Decimal(cache['vals_comp'])
        ), (c.id, 'valor')
        assert (
            sum(x['dias'] for x in contribuicoes.values())
            == (cache['dias_comp'])
        ), (c.id, 'dias')
        for missao_id, x in contribuicoes.items():
            total = esperadas[missao_id].custos['totais'][
                f'{postos[(missao_id, c.user_id)]}|c'
            ]
            assert (Decimal(total['total']), total['dias']) == (
                Decimal(x['valor']),
                x['dias'],
            ), (c.id, missao_id)
    return len(fechados)


@pytest.mark.parametrize('semente', SEMENTES_CONCORRENCIA)
async def test_concorrencia_sob_carga(
    semente, banco_run, registrar_resumo, tmp_path
):
    inicio = time.perf_counter()
    await _implantar(banco_run, tmp_path)
    rng = random.Random(semente)
    ops, plano, apagaveis, versoes = await _planejar_concorrencia(
        banco_run, rng
    )
    assert len(ops) == SESSOES_CONCORRENTES, plano
    async with banco_run.sessao() as session:
        retrato = {
            i: custos
            for i, custos in await session.execute(
                select(FragMis.id, FragMis.custos)
            )
        }

    inicio_carga = time.perf_counter()
    resultados = await _disparar(ops, rng)
    segundos_carga = time.perf_counter() - inicio_carga

    falhas = []
    por_operacao = Counter()
    motivos: dict[str, Counter] = defaultdict(Counter)
    for (rotulo, _, alvo), resultado in zip(ops, resultados, strict=True):
        if isinstance(resultado, BaseException):
            falhas.append(
                f'{rotulo}: {type(resultado).__name__}: {resultado}\n'
                + ''.join(traceback.format_exception(resultado)[-6:])
            )
            por_operacao[f'{rotulo}: EXCEÇÃO'] += 1
            continue
        por_operacao[f'{rotulo}: {resultado.status}'] += 1
        if resultado.status == 200:
            continue
        if not _recusa_conhecida(rotulo, resultado, alvo, apagaveis):
            falhas.append(f'{rotulo}: {resultado.status} {resultado.detail}')
        motivos[f'{rotulo}: {resultado.status}'][
            (resultado.detail or '').splitlines()[0][:110]
        ] += 1
    assert not falhas, '\n'.join(falhas)

    # Só se separa missão que a carga não gravou: uma gravada na carga
    # precisa bater com o cálculo nas tarifas vigentes (ou o caso é
    # investigado).
    async with banco_run.sessao() as session:
        depois = {
            i: custos
            for i, custos in await session.execute(
                select(FragMis.id, FragMis.custos)
            )
        }
    separaveis = {
        i for i, custos in depois.items() if retrato.get(i) == custos
    }
    gravadas = set(depois) - separaveis
    async with banco_run.sessao() as session:
        congeladas_no_fim = set(
            await missoes_congeladas(sorted(gravadas), session)
        )
    async with banco_run.sessao() as session:
        todas = await rc._carregar_missoes(session)
        por_comiss = {
            c.id: c for c in await rc._carregar_comissionamentos(session)
        }
    fechadas_gravadas = {
        i: sum(
            1
            for m in _missoes_do_comiss(por_comiss[i], todas)
            if m.id in gravadas
        )
        for i in plano['fechar']
        if i in por_comiss
    }
    # Missão gravada na carga e congelada no fim guarda a tarifa do instante
    # em que foi gravada (o fechamento veio antes de uma edição de diária
    # posterior). Só se aceita como explicada se toda linha de diária dela
    # usa um valor que a vigência citada de fato teve durante a carga.
    explicadas = {
        i
        for i in congeladas_no_fim
        if _usa_so_valores_da_carga(depois[i], versoes)
    }
    esperadas, resto = await _auditar_separando(
        banco_run, separaveis | explicadas
    )
    assert not resto, _resumir(resto)
    fechados = await _conferir_fechados(banco_run)
    registrar_resumo(
        f'concorrencia_{semente}',
        {
            'semente': semente,
            'sessoes': len(ops),
            'plano': plano,
            'resultados': dict(sorted(por_operacao.items())),
            'motivos_das_recusas': {
                k: dict(v) for k, v in sorted(motivos.items())
            },
            'auditoria_final_valor_congelado_separado': len(esperadas),
            'missoes_gravadas_na_carga': len(gravadas),
            'gravadas_na_carga_e_congeladas_no_fim': len(congeladas_no_fim),
            'dessas_explicadas_pela_tarifa_da_carga': len(explicadas),
            'missoes_gravadas_por_fechamento': fechadas_gravadas,
            'comissionamentos_fechados_conferidos': fechados,
            'segundos_da_carga': round(segundos_carga, 1),
            'segundos': round(time.perf_counter() - inicio, 1),
        },
    )
