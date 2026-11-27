"""Helpers dos testes de cálculo v2 (sobre os fixtures do conftest)."""

from datetime import UTC, date, datetime

from fcontrol_api.schemas.cegep.custos import (
    CustoFragMisInput,
    CustoPernoiteInput,
    CustoUserFragInput,
)
from fcontrol_api.services.custos.calculo import calcular_custos_frag_mis
from fcontrol_api.services.custos.integridade import avaliar_cache

SAO_PAULO = 3550308
CIDADE_GRUPO_2 = 2927408  # Salvador
CIDADE_SEM_GRUPO = 9999999
AGORA = datetime(2026, 3, 1, 12, 0, tzinfo=UTC)

CACHES: dict = {}


def pnt(pid, ini, fim, meia=False, acrec=False, cidade=SAO_PAULO):
    return CustoPernoiteInput(
        id=pid,
        data_ini=date.fromisoformat(ini),
        data_fim=date.fromisoformat(fim),
        meia_diaria=meia,
        acrec_desloc=acrec,
        cidade_codigo=cidade,
    )


def calcular(
    pernoites,
    users,
    acrec_desloc=False,
    origem='edicao',
    agora=AGORA,
    grupos_pg=None,
):
    return calcular_custos_frag_mis(
        CustoFragMisInput(acrec_desloc=acrec_desloc),
        [CustoUserFragInput(p_g=pg, sit=sit) for pg, sit in users],
        pernoites,
        CACHES['grupos_pg'] if grupos_pg is None else grupos_pg,
        CACHES['grupos_cidade'],
        CACHES['valores'],
        CACHES['soldos'],
        origem=origem,
        agora=agora,
    )


def avaliar(
    custos,
    pernoites,
    users=(('cp', 'c'),),
    *,
    acrec_desloc=False,
    congelada=False,
):
    """Avalia um cache já gravado frente à missão descrita pelos inputs."""
    return avaliar_cache(
        custos,
        CustoFragMisInput(acrec_desloc=acrec_desloc),
        [CustoUserFragInput(p_g=pg, sit=sit) for pg, sit in users],
        pernoites,
        congelada=congelada,
    )


def missao(pernoites, **extra):
    """Dict de missão como o router o entrega a `custo_missao`."""
    return {
        'id': 1,
        'n_doc': '001',
        'pernoites': [{'id': p.id} for p in pernoites],
        **extra,
    }
