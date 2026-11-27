"""Conversão do cache de custos v1 (sem `_meta`) para o formato v2.

O v1 não guardava as linhas por dia nem a origem do grupo da cidade, então
o resultado é um `CacheMissaoV2` com `origem='legado'`, `linhas=None` e
`grupo_cid_padrao=None`. A conversão preserva exatamente os números que a
leitura v1 devolvia: o que o total tinha além da soma dos pernoites
(acréscimo da missão, inclusive o que a v1 pagou à gratificação) vai para
`acrescimo_missao`.
"""

import hashlib
import json
from datetime import UTC, datetime
from decimal import Decimal
from typing import Annotated

from pydantic import Field, TypeAdapter, ValidationError

from fcontrol_api.schemas.cegep.custos import (
    CustoFragMisInput,
    CustoPernoiteInput,
    CustoUserFragInput,
)
from fcontrol_api.services.custos.entrada import (
    chave_pg_sit,
    gerar_hash_custos,
)
from fcontrol_api.services.custos.formato import (
    CacheMissaoV2,
    CombinacaoPernoiteV2,
    Diarias,
    MetaV2,
    PernoiteV2,
    TotalCombinacaoV2,
    chave_combinacao,
    q,
)

VERSAO_LEGADA = 1


class ConversaoInvalida(ValueError):
    """O cache v1 está incompleto ou inconsistente e não pode ser lido."""


def hash_v1(
    frag_mis: CustoFragMisInput,
    users_frag: list[CustoUserFragInput],
    pernoites: list[CustoPernoiteInput],
) -> str:
    """Hash dos inputs como a v1 o gravava em `_input_hash` (sem
    `afast`/`regres`). Cópia literal do `gerar_hash_custos` anterior ao
    formato v2; serve só para saber se o cache v1 estava em dia."""
    payload = {
        'acrec_desloc': bool(frag_mis.acrec_desloc),
        'users': sorted({f'{uf.p_g.value}|{uf.sit}' for uf in users_frag}),
        'pernoites': sorted(
            '|'.join((
                str(p.id),
                p.data_ini.isoformat(),
                p.data_fim.isoformat(),
                str(int(p.meia_diaria)),
                str(int(p.acrec_desloc)),
                str(p.cidade_codigo),
            ))
            for p in pernoites
        ),
    }
    raw = json.dumps(payload, sort_keys=True, separators=(',', ':'))
    return hashlib.sha256(raw.encode('utf-8')).hexdigest()


def _numero_custo_valido(valor) -> bool:
    """Zero é válido; ausência, booleano e valores não finitos não são."""
    return (
        isinstance(valor, (int, float, Decimal))
        and not isinstance(valor, bool)
        and Decimal(str(valor)).is_finite()
        and valor >= 0
    )


def bloco_custo_valido(bloco, *, pernoite: bool = False) -> bool:
    """Valida os campos obrigatórios de um bloco do cache v1."""
    campo = 'subtotal' if pernoite else 'total_valor'
    if not isinstance(bloco, dict) or not _numero_custo_valido(
        bloco.get(campo)
    ):
        return False
    if any(
        campo in bloco and not _numero_custo_valido(bloco[campo])
        for campo in ('dias', 'diarias')
    ):
        return False
    if pernoite:
        vals = bloco.get('vals')
        if not isinstance(vals, list) or any(
            not isinstance(v, dict)
            or not _numero_custo_valido(v.get('valor'))
            or not _numero_custo_valido(v.get('qtd'))
            for v in vals
        ):
            return False
    return True


def _bloco_utilizavel(bloco, *, pernoite: bool = False) -> bool:
    return bloco_custo_valido(bloco, pernoite=pernoite) and not bloco.get(
        'referencia_ausente'
    )


_DIAS = TypeAdapter(Annotated[int, Field(ge=0)])
_DIARIAS = TypeAdapter(Diarias)


def ler_total_v1(bloco: dict, custos_v1: dict) -> tuple[Decimal, int, Decimal]:
    """Valor, dias e diárias de uma combinação, já normalizados.

    Fonte única da leitura do bloco de `totais_pg_sit`: dias e diárias,
    quando o bloco não os traz, vêm de `total_dias`/`total_diarias` da
    missão. Valem as mesmas regras dos campos de `TotalCombinacaoV2`
    (dias inteiro >= 0; diárias >= 0 com uma casa, quantizadas), então a
    conversão e o histórico aceitam ou rejeitam os mesmos valores.

    Raises:
        ValidationError: dias ou diárias fora das regras do modelo.
        ArithmeticError: `total_valor` ou diárias não numéricos.
    """
    return (
        q(Decimal(str(bloco['total_valor']))),
        _DIAS.validate_python(
            bloco.get('dias', custos_v1.get('total_dias', 0))
        ),
        _DIARIAS.validate_python(
            Decimal(
                str(bloco.get('diarias', custos_v1.get('total_diarias', 0)))
            )
        ),
    )


def _converter(
    custos_v1: dict,
    frag_mis: CustoFragMisInput,
    users_frag: list[CustoUserFragInput],
    pernoites: list[CustoPernoiteInput],
) -> CacheMissaoV2:
    combinacoes = [
        (chave_pg_sit(p_g, sit), chave_combinacao(p_g, sit))
        for p_g, sit in sorted({(uf.p_g.value, uf.sit) for uf in users_frag})
    ]

    pernoites_v2: dict[str, PernoiteV2] = {}
    for pnt in sorted(pernoites, key=lambda p: (p.data_ini, p.data_fim, p.id)):
        bloco = custos_v1.get(f'pernoite_{pnt.id}')
        if not isinstance(bloco, dict):
            raise ConversaoInvalida(f'pernoite {pnt.id} ausente no cache')
        blocos = {}
        for chave_v1, chave in combinacoes:
            b = bloco.get(chave_v1)
            if not _bloco_utilizavel(b, pernoite=True):
                raise ConversaoInvalida(
                    f'pernoite {pnt.id}: bloco {chave_v1} ausente ou inválido'
                )
            blocos[chave] = CombinacaoPernoiteV2(
                grupo_pg=b.get('grupo_pg'),
                linhas=None,
                subtotal=q(Decimal(str(b['subtotal']))),
                dias=b.get('dias', bloco.get('dias', 0)),
                diarias=Decimal(str(b.get('diarias', 0))),
            )
        pernoites_v2[str(pnt.id)] = PernoiteV2(
            cidade=pnt.cidade_codigo,
            grupo_cid=bloco.get('grupo_cid', 3),
            grupo_cid_padrao=None,
            data_ini=pnt.data_ini,
            data_fim=pnt.data_fim,
            meia_diaria=pnt.meia_diaria,
            acrescimo=q(Decimal(str(bloco.get('ac_desloc', 0)))),
            combinacoes=blocos,
        )

    totais_v1 = custos_v1.get('totais_pg_sit', {})
    if not isinstance(totais_v1, dict):
        raise ConversaoInvalida('totais_pg_sit inválido')

    totais: dict[str, TotalCombinacaoV2] = {}
    if not pernoites and totais_v1 == {}:
        # A v1 podia gravar `acrec_desloc_missao` mesmo sem pernoites, mas
        # sem eles nunca houve custo: o formato recusa o acréscimo.
        for _, chave in combinacoes:
            totais[chave] = TotalCombinacaoV2(
                total=Decimal(0),
                dias=0,
                diarias=Decimal(0),
                acrescimo_missao=Decimal(0),
            )
    else:
        for chave_v1, chave in combinacoes:
            t = totais_v1.get(chave_v1)
            if not _bloco_utilizavel(t):
                raise ConversaoInvalida(
                    f'total {chave_v1} ausente ou inválido'
                )
            total, dias, diarias = ler_total_v1(t, custos_v1)
            soma = sum(
                (p.combinacoes[chave].subtotal for p in pernoites_v2.values()),
                Decimal(0),
            )
            if total < soma:
                raise ConversaoInvalida(
                    f'total {chave_v1} menor que a soma dos pernoites'
                )
            totais[chave] = TotalCombinacaoV2(
                total=total,
                dias=dias,
                diarias=diarias,
                acrescimo_missao=total - soma,
            )

    return CacheMissaoV2(
        meta=MetaV2(
            versao_formula=VERSAO_LEGADA,
            input_hash=gerar_hash_custos(frag_mis, users_frag, pernoites),
            calculado_em=datetime.now(UTC),
            origem='legado',
        ),
        pernoites=pernoites_v2,
        totais=totais,
    )


def converter_legado(
    custos_v1: dict,
    frag_mis: CustoFragMisInput,
    users_frag: list[CustoUserFragInput],
    pernoites: list[CustoPernoiteInput],
) -> tuple[CacheMissaoV2, bool]:
    """Converte o cache v1 de uma missão para o formato v2.

    Devolve o cache convertido e se o `_input_hash` v1 conferia com os
    dados atuais (`True` quando o v1 não tinha hash). O `input_hash` do
    resultado é sempre o v2 dos dados atuais.

    Raises:
        ConversaoInvalida: bloco ausente, inválido, com referência ausente
            ou totais incoerentes com os pernoites.
    """
    try:
        cache = _converter(custos_v1, frag_mis, users_frag, pernoites)
    except (ValidationError, ArithmeticError) as exc:
        raise ConversaoInvalida(str(exc)) from exc
    armazenado = custos_v1.get('_input_hash')
    hash_confere = not armazenado or armazenado == hash_v1(
        frag_mis, users_frag, pernoites
    )
    return cache, hash_confere
