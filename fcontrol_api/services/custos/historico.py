"""Histórico de recálculo dos custos de missão.

Grava uma linha em `cegep.custo_historico` sempre que o valor, os dias ou
as diárias de alguma combinação (`p_g|sit`) mudam entre o cache anterior e
o novo. Guarda só esses três números por combinação, não o cache inteiro.
Aceita cache v1 e v2 dos dois lados.
"""

import re

from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from fcontrol_api.models.cegep.custos import CustoHistorico
from fcontrol_api.services.custos.formato import CacheMissaoV2
from fcontrol_api.services.custos.legado import (
    bloco_custo_valido,
    ler_total_v1,
)

COMBINACAO_ZERO = {'total': '0.00', 'dias': 0, 'diarias': '0.0'}
_CHAVE_V1 = re.compile(r'^pg_(?P<pg>.+)_sit_(?P<sit>.+)$')


def totais_resumo(
    custos_jsonb: dict | None,
) -> tuple[int | None, dict[str, dict]]:
    """Versão da fórmula e `{p_g|sit: {total, dias, diarias}}` de um cache.

    Dinheiro e diárias em texto decimal (`'95.00'`, `'1.5'`), dias inteiro.
    Cache vazio devolve `(None, {})`; v1 (sem `_meta`) devolve versão `1`
    e converte as chaves `pg_X_sit_Y` em `X|Y`.
    """
    if not custos_jsonb or not isinstance(custos_jsonb, dict):
        return None, {}

    if '_meta' in custos_jsonb:
        # Cache v2 que não valida não tem total confiável: resumo vazio.
        # `ArithmeticError`: texto decimal absurdo (`1E+30`) estoura o
        # validador com `InvalidOperation`, como em `avaliar_cache`.
        try:
            cache = CacheMissaoV2.model_validate(custos_jsonb)
        except (ValidationError, ArithmeticError):
            return None, {}
        return cache.meta.versao_formula, {
            chave: {
                'total': str(total.total),
                'dias': total.dias,
                'diarias': str(total.diarias),
            }
            for chave, total in cache.totais.items()
        }

    # Na v1, bloco inválido ou ausente é pulado; vale zero na comparação.
    blocos = custos_jsonb.get('totais_pg_sit')
    if not isinstance(blocos, dict):
        return 1, {}
    totais: dict[str, dict] = {}
    for chave, bloco in blocos.items():
        casou = _CHAVE_V1.match(chave)
        if casou is None or not bloco_custo_valido(bloco):
            continue
        try:
            total, dias, diarias = ler_total_v1(bloco, custos_jsonb)
        except (ArithmeticError, TypeError, ValueError):
            # `ValidationError` é `ValueError`: leitura que a conversão
            # também rejeitaria.
            continue
        resumo = {'total': str(total), 'dias': dias, 'diarias': str(diarias)}
        totais[f'{casou["pg"]}|{casou["sit"]}'] = resumo
    return 1, totais


def _mudou(antes: dict[str, dict], depois: dict[str, dict]) -> bool:
    """Diferença entre dois resumos, com combinação ausente como zero.

    A v1 sem pernoites gravava `totais_pg_sit` vazio e a v2 grava a
    combinação zerada: não é mudança.
    """
    return any(
        antes.get(chave, COMBINACAO_ZERO) != depois.get(chave, COMBINACAO_ZERO)
        for chave in antes.keys() | depois.keys()
    )


def _deve_registrar(
    versao_antes: int | None,
    totais_antes: dict[str, dict],
    totais_depois: dict[str, dict],
) -> bool:
    if versao_antes is None:
        # Criação: não há cache anterior para comparar.
        return totais_antes != totais_depois
    return _mudou(totais_antes, totais_depois)


def historico_previsto(
    custos_antes: dict | None, custos_depois: dict | None
) -> bool:
    """Se `registrar_historico` inseriria linha para esse par de caches
    (o `simular` do script de reconciliação conta com isto)."""
    versao_antes, totais_antes = totais_resumo(custos_antes)
    _, totais_depois = totais_resumo(custos_depois)
    return _deve_registrar(versao_antes, totais_antes, totais_depois)


async def registrar_historico(
    session: AsyncSession,
    missao_id: int,
    custos_antes: dict | None,
    custos_depois: dict | None,
    origem: str,
    user_id: int | None,
    *,
    flush: bool = True,
) -> bool:
    """Insere o histórico se valor, dias ou diárias mudaram; devolve se
    inseriu.

    `flush=False` deixa a linha pendente na sessão: quem grava em lote
    (recálculo por tarifa) faz um único `flush` no fim, em vez de um por
    missão."""
    versao_antes, totais_antes = totais_resumo(custos_antes)
    versao_depois, totais_depois = totais_resumo(custos_depois)
    if not _deve_registrar(versao_antes, totais_antes, totais_depois):
        return False

    session.add(
        CustoHistorico(
            missao_id=missao_id,
            origem=origem,
            # 0 significa "sem cache depois" (a coluna não aceita NULL).
            versao_depois=versao_depois or 0,
            totais_depois=totais_depois,
            versao_antes=versao_antes,
            totais_antes=totais_antes if versao_antes is not None else None,
            user_id=user_id,
        )
    )
    if flush:
        await session.flush()
    return True
