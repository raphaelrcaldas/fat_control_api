"""Domínio de custos de missão/comissionamento.

Reúne tudo que materializa, lê e verifica o cache de custos (`FragMis.custos`),
antes espalhado entre `utils/financeiro.py` e `services/financeiro.py`.

Submódulos:
- `calculo`: materialização do JSONB de custos (cálculo puro, sem I/O).
- `leitura`: montagem do cache avaliado para o frontend.
- `entrada`: chave canônica pg+sit e hash dos inputs locais.
- `legado`: conversão do cache v1 (sem `_meta`) para o formato v2.
- `integridade`: avaliação do cache (`avaliar_cache`) e comparação com o
  cálculo (`comparar_com_calculo`).
- `cache_ref`: caches de referência (diárias, soldos, grupos).

Fluxo: `carregar_caches_custo` -> `calcular_custos_frag_mis` (grava em
`custos`, com `_meta.input_hash`) -> `avaliar_cache` (compara o hash atual
com o armazenado) -> `custo_missao`/`totais_combinacao` (leem).
"""

from fcontrol_api.services.custos.cache_ref import (
    cache_diarias,
    cache_soldos,
    carregar_caches_custo,
    fotografar_caches_custo,
)
from fcontrol_api.services.custos.calculo import calcular_custos_frag_mis
from fcontrol_api.services.custos.integridade import (
    AvaliacaoCusto,
    SituacaoCusto,
    avaliar_cache,
    comparar_com_calculo,
    gerar_hash_custos,
)
from fcontrol_api.services.custos.legado import (
    ConversaoInvalida,
    converter_legado,
)
from fcontrol_api.services.custos.leitura import (
    custo_missao,
    dias_universais,
    totais_combinacao,
    total_combinacao,
    vals_de_linhas,
)

__all__ = [
    'AvaliacaoCusto',
    'ConversaoInvalida',
    'SituacaoCusto',
    'avaliar_cache',
    'cache_diarias',
    'cache_soldos',
    'calcular_custos_frag_mis',
    'carregar_caches_custo',
    'comparar_com_calculo',
    'converter_legado',
    'custo_missao',
    'dias_universais',
    'fotografar_caches_custo',
    'gerar_hash_custos',
    'total_combinacao',
    'totais_combinacao',
    'vals_de_linhas',
]
