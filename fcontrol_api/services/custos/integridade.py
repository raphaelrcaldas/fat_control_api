"""Integridade do cache de custos: avaliação e comparação com o cálculo.

`avaliar_cache` diz, para uma missão, se o JSONB gravado em
`FragMis.custos` pode ser lido como está (`ok`), se é de uma fórmula
anterior, se os dados da missão mudaram depois do cálculo ou se a estrutura
está inválida. Cache sem `_meta` é v1 e passa por `legado.converter_legado`.

A chave `pg_<valor>_sit_<valor>` e o hash dos inputs vivem em `entrada`
(módulo-folha, para `legado` poder usá-los) e são reexportados aqui, que
continua sendo o ponto de importação público.
"""

from dataclasses import dataclass

from pydantic import ValidationError

from fcontrol_api.schemas.cegep.custos import (
    CustoFragMisInput,
    CustoPernoiteInput,
    CustoUserFragInput,
    SituacaoCusto,
)
from fcontrol_api.services.custos.calculo import VERSAO_FORMULA
from fcontrol_api.services.custos.entrada import (
    chave_pg_sit,
    gerar_hash_custos,
)
from fcontrol_api.services.custos.formato import (
    CacheMissaoV2,
    chave_combinacao,
)
from fcontrol_api.services.custos.legado import (
    ConversaoInvalida,
    converter_legado,
)

MAX_DIVERGENCIAS = 20

__all__ = [
    'AvaliacaoCusto',
    'SituacaoCusto',
    'avaliar_cache',
    'chave_pg_sit',
    'comparar_com_calculo',
    'gerar_hash_custos',
]

# Da menos para a mais grave.
_GRAVIDADE: tuple[SituacaoCusto, ...] = (
    'ok',
    'formula_anterior',
    'dados_alterados',
    'estrutura_invalida',
)


@dataclass(frozen=True)
class AvaliacaoCusto:
    cache: CacheMissaoV2 | None
    situacao: SituacaoCusto
    por_combinacao: dict[str, SituacaoCusto]


def _pior(*situacoes: SituacaoCusto) -> SituacaoCusto:
    return max(situacoes, key=_GRAVIDADE.index)


def _situacao_do_cache(
    cache: CacheMissaoV2, hash_atual: str, *, congelada: bool
) -> SituacaoCusto:
    if cache.meta.input_hash != hash_atual:
        return 'dados_alterados'
    if cache.meta.versao_formula < VERSAO_FORMULA and not congelada:
        return 'formula_anterior'
    return 'ok'


def avaliar_cache(
    custos_jsonb: dict | None,
    frag_mis: CustoFragMisInput,
    users_frag: list[CustoUserFragInput],
    pernoites: list[CustoPernoiteInput],
    *,
    congelada: bool,
) -> AvaliacaoCusto:
    """Avalia o cache de custos de uma missão frente aos dados atuais.

    - Cache vazio ou ausente: `ok` sem pernoites (custo zero, `cache=None`);
      `estrutura_invalida` com pernoites.
    - Cache sem `_meta` (v1): convertido; `ok` (congelada) ou
      `formula_anterior` (viva) se o hash v1 conferia, senão
      `dados_alterados`.
    - Cache v2: validado; hash diferente é `dados_alterados`; fórmula
      anterior em missão viva é `formula_anterior`.
    - Combinação atual ausente nos totais: `estrutura_invalida` só para
      ela; a missão fica com a pior situação entre as suas e a geral.

    Estrutura que não valida (inclusive aritmética absurda) nunca levanta:
    vira `estrutura_invalida`.
    """
    chaves = sorted({chave_combinacao(uf.p_g, uf.sit) for uf in users_frag})
    if not custos_jsonb or not isinstance(custos_jsonb, dict):
        situacao: SituacaoCusto = 'estrutura_invalida' if pernoites else 'ok'
        return AvaliacaoCusto(None, situacao, dict.fromkeys(chaves, situacao))

    invalida = AvaliacaoCusto(
        None, 'estrutura_invalida', dict.fromkeys(chaves, 'estrutura_invalida')
    )
    try:
        if '_meta' in custos_jsonb:
            cache = CacheMissaoV2.model_validate(custos_jsonb)
            geral = _situacao_do_cache(
                cache,
                gerar_hash_custos(frag_mis, users_frag, pernoites),
                congelada=congelada,
            )
        else:
            cache, hash_confere = converter_legado(
                custos_jsonb, frag_mis, users_frag, pernoites
            )
            if not hash_confere:
                geral = 'dados_alterados'
            else:
                geral = 'ok' if congelada else 'formula_anterior'
    except (ConversaoInvalida, ValidationError, ArithmeticError):
        return invalida

    # Com o hash conferindo, os pernoites do cache têm de ser os da missão
    # (senão o cache foi adulterado com totais refeitos). Com hash
    # divergente, pernoite a mais ou a menos é só dado alterado.
    if geral != 'dados_alterados' and set(cache.pernoites) != {
        str(p.id) for p in pernoites
    }:
        return invalida

    por_combinacao: dict[str, SituacaoCusto] = {
        chave: geral if chave in cache.totais else 'estrutura_invalida'
        for chave in chaves
    }
    return AvaliacaoCusto(
        cache, _pior(geral, *por_combinacao.values()), por_combinacao
    )


def _data(valor) -> str:
    return valor.strftime('%d/%m/%Y')


def _divergencias_linhas(rotulo: str, gravadas, frescas) -> list[str]:
    por_data = {linha.data: linha for linha in gravadas}
    fresca_por_data = {linha.data: linha for linha in frescas}
    mensagens = []
    for data in sorted(
        por_data.keys() | fresca_por_data.keys(),
        key=lambda d: (d is None, d),
    ):
        nome = 'de acréscimo' if data is None else _data(data)
        a, b = por_data.get(data), fresca_por_data.get(data)
        if a is None:
            mensagens.append(f'{rotulo}: linha {nome} ausente no gravado')
        elif b is None:
            mensagens.append(f'{rotulo}: linha {nome} ausente no cálculo')
        elif a != b:
            mensagens.append(f'{rotulo}: linha {nome} diverge')
    return mensagens


def _divergencias_campos(rotulo: str, gravado, fresco, campos) -> list[str]:
    return [
        f'{rotulo}: {nome} gravado {getattr(gravado, campo)}, '
        f'calculado {getattr(fresco, campo)}'
        for campo, nome in campos
        if getattr(gravado, campo) != getattr(fresco, campo)
    ]


def comparar_com_calculo(
    gravado: CacheMissaoV2, fresco: CacheMissaoV2
) -> list[str]:
    """Diferenças legíveis (no máximo 20) entre o cache gravado e o cálculo.

    Compara pernoites e totais, mais `versao_formula` e `input_hash`;
    ignora `calculado_em` e `origem`. Linhas só são comparadas quando o
    gravado as tem (cache convertido do legado compara os subtotais).
    """
    mensagens: list[str] = []
    if gravado.meta.versao_formula != fresco.meta.versao_formula:
        mensagens.append(
            f'versão da fórmula {gravado.meta.versao_formula}, '
            f'atual {fresco.meta.versao_formula}'
        )
    if gravado.meta.input_hash != fresco.meta.input_hash:
        mensagens.append('dados da missão diferem do cálculo')

    ids = sorted(
        gravado.pernoites.keys() | fresco.pernoites.keys(),
        key=lambda i: (len(i), i),
    )
    for pid in ids:
        pg, pf = gravado.pernoites.get(pid), fresco.pernoites.get(pid)
        if pg is None or pf is None:
            lado = 'gravado' if pg is None else 'cálculo'
            mensagens.append(f'pernoite {pid} ausente no {lado}')
            continue
        campos = [
            ('cidade', 'cidade'),
            ('grupo_cid', 'grupo da cidade'),
            ('data_ini', 'início'),
            ('data_fim', 'fim'),
            ('meia_diaria', 'meia diária'),
            ('acrescimo', 'acréscimo'),
        ]
        # O legado não registrava a origem do grupo (None): não compara.
        if pg.grupo_cid_padrao is not None and pf.grupo_cid_padrao is not None:
            campos.insert(2, ('grupo_cid_padrao', 'grupo da cidade padrão'))
        mensagens += _divergencias_campos(f'pernoite {pid}', pg, pf, campos)
        for chave in sorted(pg.combinacoes.keys() | pf.combinacoes.keys()):
            rotulo = f'pernoite {pid}, {chave}'
            cg, cf = pg.combinacoes.get(chave), pf.combinacoes.get(chave)
            if cg is None or cf is None:
                lado = 'gravado' if cg is None else 'cálculo'
                mensagens.append(f'{rotulo}: ausente no {lado}')
                continue
            mensagens += _divergencias_campos(
                rotulo, cg, cf, [('grupo_pg', 'grupo do posto')]
            )
            if cg.linhas is None or cf.linhas is None:
                mensagens += _divergencias_campos(
                    rotulo, cg, cf, [('subtotal', 'subtotal')]
                )
            else:
                mensagens += _divergencias_linhas(rotulo, cg.linhas, cf.linhas)
            mensagens += _divergencias_campos(
                rotulo,
                cg,
                cf,
                [('dias', 'dias'), ('diarias', 'diárias')],
            )

    for chave in sorted(gravado.totais.keys() | fresco.totais.keys()):
        rotulo = f'combinação {chave}'
        tg, tf = gravado.totais.get(chave), fresco.totais.get(chave)
        if tg is None or tf is None:
            lado = 'gravado' if tg is None else 'cálculo'
            mensagens.append(f'{rotulo}: ausente no {lado}')
            continue
        mensagens += _divergencias_campos(
            rotulo,
            tg,
            tf,
            [
                ('total', 'total'),
                ('dias', 'dias'),
                ('diarias', 'diárias'),
                ('acrescimo_missao', 'acréscimo da missão'),
            ],
        )
    return mensagens[:MAX_DIVERGENCIAS]
