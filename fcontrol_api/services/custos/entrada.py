"""Chave canônica pg+sit e hash dos inputs locais do cache de custos.

Módulo-folha: `legado` (conversão do cache v1) e `integridade` (avaliação)
precisam do hash v2 e não podem depender um do outro. `integridade`
reexporta estes nomes, que continuam sendo o ponto de importação público.

A chave `pg_<valor>_sit_<valor>` é a do cache v1 (e das telas que ainda o
leem); o cache v2 usa `formato.chave_combinacao` (`p_g|sit`).
"""

import hashlib
import json
from enum import Enum

from fcontrol_api.schemas.cegep.custos import (
    CustoFragMisInput,
    CustoPernoiteInput,
    CustoUserFragInput,
)


def chave_pg_sit(p_g, sit: str) -> str:
    """Monta a chave canônica pg+sit do cache de custos.

    Aceita `p_g` como str ou PostoGradEnum: na mesma sessão de escrita o
    objeto ORM pode ainda conter o enum (antes do refresh), e `f'{enum}'`
    produziria 'PostoGradEnum.S3' em vez de '3s'. Normaliza sempre para o
    valor, garantindo que escrita e leitura gerem exatamente a mesma chave.
    """
    pg = p_g.value if isinstance(p_g, Enum) else p_g
    return f'pg_{pg}_sit_{sit}'


def gerar_hash_custos(
    frag_mis: CustoFragMisInput,
    users_frag: list[CustoUserFragInput],
    pernoites: list[CustoPernoiteInput],
) -> str:
    """Hash canônico (sha256) dos inputs locais que determinam o cache de
    custos de uma missão.

    Permite detectar drift entre o cache materializado em `custos` e os
    dados atuais da missão. Os militares entram como conjunto único de
    (p_g, sit): o cache é construído por combinação única, então militares
    repetidos não alteram a integridade. Recebe os mesmos schemas validados
    usados por `calcular_custos_frag_mis`, garantindo que escrita e
    verificação derivem o hash da mesma representação canônica.
    """
    payload = {
        'acrec_desloc': bool(frag_mis.acrec_desloc),
        'afast': frag_mis.afast.isoformat() if frag_mis.afast else None,
        'regres': frag_mis.regres.isoformat() if frag_mis.regres else None,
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
