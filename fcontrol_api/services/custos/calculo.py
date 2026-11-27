"""Cálculo puro dos custos de uma missão (cache v2, JSONB).

Funções sem I/O: recebem os inputs validados (schemas) e os caches de
referência já carregados, e devolvem o dump do `CacheMissaoV2` que é
gravado em `FragMis.custos`. O formato (linhas por dia, referências
usadas, totais e `_meta`) está em `formato`; o hash dos inputs vem de
`entrada`. Sem valor vigente o cálculo não grava nada: levanta
`ReferenciasAusentes` com todas as faltas (design D5/D6).
"""

from datetime import UTC, date, datetime
from decimal import Decimal

from fcontrol_api.schemas.cegep.custos import (
    CustoFragMisInput,
    CustoPernoiteInput,
    CustoUserFragInput,
)
from fcontrol_api.services.custos.entrada import gerar_hash_custos
from fcontrol_api.services.custos.formato import (
    FATORES,
    CacheMissaoV2,
    CombinacaoPernoiteV2,
    LinhaV2,
    MetaV2,
    Origem,
    PernoiteV2,
    RefV2,
    TotalCombinacaoV2,
    chave_combinacao,
    q,
)
from fcontrol_api.services.custos.referencias import (
    FaltaReferencia,
    ReferenciasAusentes,
    resolver_referencia,
)
from fcontrol_api.utils.datas import listar_datas_entre

VERSAO_FORMULA = 2
ACRESCIMO = Decimal('95.00')
GRUPO_CIDADE_PADRAO = 3


def _linha(
    tipo: str, base: Decimal, data: date | None = None, ref=None
) -> LinhaV2:
    fator = FATORES[tipo]
    return LinhaV2(
        data=data,
        tipo=tipo,
        base=base,
        fator=fator,
        valor=q(base * fator),
        ref=None if ref is None else RefV2(**ref),
    )


def _combinacao(
    p_g: str,
    sit: str,
    pnt: CustoPernoiteInput,
    datas_gratificacao: list[date],
    grupo_pg: int | None,
    grupo_cid: int,
    valores_cache: dict,
    soldos_cache: dict,
    faltas: list[FaltaReferencia],
) -> CombinacaoPernoiteV2 | None:
    """Linhas de um pernoite para um (p_g, sit); None se faltou referência
    (as faltas vão para `faltas` e o cálculo segue coletando)."""
    linhas: list[LinhaV2] = []
    falhou = False

    if sit == 'g':
        for dia in datas_gratificacao:
            ref = resolver_referencia(dia, soldos_cache.get(p_g, []))
            if ref is None:
                faltas.append(FaltaReferencia(p_g, sit, 'soldo', dia))
                falhou = True
                continue
            linhas.append(
                _linha(
                    'gratificacao',
                    ref.valor,
                    dia,
                    {'tabela': 'soldo', 'id': ref.id},
                )
            )
    else:
        datas = listar_datas_entre(pnt.data_ini, pnt.data_fim)
        remuneradas = [(dia, 'diaria') for dia in datas[:-1]]
        if pnt.meia_diaria and datas:
            remuneradas.append((datas[-1], 'meia_diaria'))
        lista = valores_cache.get((grupo_pg, grupo_cid), [])
        for dia, tipo in remuneradas:
            ref = None if grupo_pg is None else resolver_referencia(dia, lista)
            if ref is None:
                faltas.append(
                    FaltaReferencia(
                        p_g,
                        sit,
                        'diaria',
                        dia,
                        pnt.cidade_codigo,
                        grupo_pg,
                        grupo_cid,
                    )
                )
                falhou = True
                continue
            linhas.append(
                _linha(
                    tipo,
                    ref.valor,
                    dia,
                    {'tabela': 'diaria', 'id': ref.id},
                )
            )
        if pnt.acrec_desloc:
            linhas.append(_linha('acrescimo_pernoite', ACRESCIMO))

    if falhou:
        return None
    return CombinacaoPernoiteV2(
        grupo_pg=grupo_pg,
        linhas=linhas,
        subtotal=sum((linha.valor for linha in linhas), Decimal(0)),
        dias=len({linha.data for linha in linhas if linha.data}),
        diarias=sum(
            (
                linha.fator
                for linha in linhas
                if linha.tipo in {'diaria', 'meia_diaria'}
            ),
            Decimal(0),
        ),
    )


def calcular_custos_frag_mis(
    frag_mis: CustoFragMisInput,
    users_frag: list[CustoUserFragInput],
    pernoites: list[CustoPernoiteInput],
    grupos_pg: dict[str, int],
    grupos_cidade: dict[int, int],
    valores_cache: dict,
    soldos_cache: dict,
    *,
    origem: Origem,
    agora: datetime | None = None,
) -> dict:
    """Calcula o cache v2 de custos de uma missão (dump do `CacheMissaoV2`).

    Estrutura (ver `formato.CacheMissaoV2`):
    `_meta` (versão da fórmula, hash dos inputs, instante e origem),
    `pernoites[<id>]` (cidade, grupo, datas e, por combinação `p_g|sit`,
    as linhas por dia com a referência usada) e `totais[<p_g|sit>]`.

    Args:
        frag_mis: dados da missão (validados com Pydantic)
        users_frag: militares da missão com p_g e sit (validados)
        pernoites: pernoites da missão (validados)
        grupos_pg: pg_short -> grupo_pg
        grupos_cidade: código da cidade -> grupo da cidade (padrão 3)
        valores_cache: diárias por (grupo_pg, grupo_cid)
        soldos_cache: soldos por pg_short
        origem: motivo do cálculo (grava-se em `_meta.origem`)
        agora: instante do cálculo (padrão: agora, UTC)

    Raises:
        ReferenciasAusentes: algum dia remunerado sem diária/soldo vigente,
            com todas as faltas de todos os pernoites e combinações.
    """
    combinacoes = sorted({(uf.p_g.value, uf.sit) for uf in users_frag})
    chaves = [chave_combinacao(p_g, sit) for p_g, sit in combinacoes]

    faltas: list[FaltaReferencia] = []
    pernoites_v2: dict[str, PernoiteV2] = {}
    # A gratificação remunera datas inclusivas. Na troca de cidade o dia
    # compartilhado pertence ao primeiro trecho cronológico, uma única vez.
    datas_pagas: set[date] = set()
    for pnt in sorted(pernoites, key=lambda p: (p.data_ini, p.data_fim, p.id)):
        datas_pnt = listar_datas_entre(pnt.data_ini, pnt.data_fim)
        datas_gratificacao = [d for d in datas_pnt if d not in datas_pagas]
        datas_pagas.update(datas_pnt)
        grupo_cid = grupos_cidade.get(pnt.cidade_codigo, GRUPO_CIDADE_PADRAO)

        blocos = {}
        for (p_g, sit), chave in zip(combinacoes, chaves, strict=True):
            blocos[chave] = _combinacao(
                p_g,
                sit,
                pnt,
                datas_gratificacao,
                grupos_pg.get(p_g),
                grupo_cid,
                valores_cache,
                soldos_cache,
                faltas,
            )
        if faltas:
            continue
        pernoites_v2[str(pnt.id)] = PernoiteV2(
            cidade=pnt.cidade_codigo,
            grupo_cid=grupo_cid,
            grupo_cid_padrao=pnt.cidade_codigo not in grupos_cidade,
            data_ini=pnt.data_ini,
            data_fim=pnt.data_fim,
            meia_diaria=pnt.meia_diaria,
            acrescimo=ACRESCIMO if pnt.acrec_desloc else Decimal(0),
            combinacoes=blocos,
        )

    if faltas:
        raise ReferenciasAusentes(faltas)

    # Missão sem pernoites não tem acréscimo (como na v1); gratificação
    # (2% do soldo, sem diária) também não recebe o acréscimo da missão.
    totais: dict[str, TotalCombinacaoV2] = {}
    for (_, sit), chave in zip(combinacoes, chaves, strict=True):
        blocos = [p.combinacoes[chave] for p in pernoites_v2.values()]
        acrescimo = (
            ACRESCIMO
            if frag_mis.acrec_desloc and sit != 'g' and pernoites_v2
            else Decimal(0)
        )
        totais[chave] = TotalCombinacaoV2(
            total=sum((b.subtotal for b in blocos), Decimal(0)) + acrescimo,
            dias=sum(b.dias for b in blocos),
            diarias=sum((b.diarias for b in blocos), Decimal(0)),
            acrescimo_missao=acrescimo,
        )

    cache = CacheMissaoV2(
        meta=MetaV2(
            versao_formula=VERSAO_FORMULA,
            input_hash=gerar_hash_custos(frag_mis, users_frag, pernoites),
            calculado_em=agora or datetime.now(UTC),
            origem=origem,
        ),
        pernoites=pernoites_v2,
        totais=totais,
    )
    return cache.dump()
