"""Testes da integridade do cache de custos.

`integridade.py` reexporta a chave canônica `pg_<valor>_sit_<valor>` e o hash
dos inputs (definidos em `entrada.py`), avalia o cache gravado frente à
missão atual (`avaliar_cache`) e compara-o com um cálculo novo
(`comparar_com_calculo`). Estes testes blindam a rede de segurança que
impede a leitura de produzir dinheiro errado quando o cache está defasado em
relação aos militares/pernoites atuais da missão.
"""

from copy import deepcopy
from datetime import date, datetime
from decimal import Decimal

import pytest

from fcontrol_api.enums.posto_grad import PostoGradEnum
from fcontrol_api.models.cegep.diarias import DiariaValor
from fcontrol_api.schemas.cegep.custos import (
    CustoFragMisInput,
    CustoPernoiteInput,
    CustoUserFragInput,
)
from fcontrol_api.services.custos.formato import CacheMissaoV2
from fcontrol_api.services.custos.integridade import (
    AvaliacaoCusto,
    avaliar_cache,
    chave_pg_sit,
    comparar_com_calculo,
    gerar_hash_custos,
)
from fcontrol_api.services.custos.legado import hash_v1
from tests.services.custos.helpers import (
    AGORA,
    CIDADE_SEM_GRUPO,
    calcular,
    pnt,
)


def _frag(acrec_desloc=False):
    return CustoFragMisInput(acrec_desloc=acrec_desloc)


def _user(p_g=PostoGradEnum.CP, sit='c'):
    return CustoUserFragInput(p_g=p_g, sit=sit)


def _pernoite(
    id=1,
    data_ini=date(2026, 2, 1),
    data_fim=date(2026, 2, 3),
    meia_diaria=False,
    acrec_desloc=False,
    cidade_codigo=3550308,
):
    return CustoPernoiteInput(
        id=id,
        data_ini=data_ini,
        data_fim=data_fim,
        meia_diaria=meia_diaria,
        acrec_desloc=acrec_desloc,
        cidade_codigo=cidade_codigo,
    )


# --- chave_pg_sit ---


def test_chave_pg_sit_com_string():
    """String simples produz a chave canônica."""
    assert chave_pg_sit('3s', 'c') == 'pg_3s_sit_c'


def test_chave_pg_sit_com_enum_usa_value():
    """Enum é normalizado para .value (evita 'PostoGradEnum.S3').

    Este é o bug histórico que motivou a fonte única: na mesma sessão de
    escrita o ORM pode conter o enum, e f'{enum}' geraria a chave errada.
    """
    chave = chave_pg_sit(PostoGradEnum.CP, 'g')
    assert chave == f'pg_{PostoGradEnum.CP.value}_sit_g'
    assert 'PostoGradEnum' not in chave


def test_chave_pg_sit_enum_e_string_coincidem():
    """Escrita (enum) e leitura (str) geram exatamente a mesma chave."""
    assert chave_pg_sit(PostoGradEnum.CP, 'c') == chave_pg_sit(
        PostoGradEnum.CP.value, 'c'
    )


# --- gerar_hash_custos: determinismo ---


def test_hash_deterministico_mesmos_inputs():
    """Mesmos inputs sempre produzem o mesmo hash."""
    frag = _frag()
    users = [_user()]
    pernoites = [_pernoite()]

    h1 = gerar_hash_custos(frag, users, pernoites)
    h2 = gerar_hash_custos(frag, users, pernoites)

    assert h1 == h2
    assert len(h1) == 64  # sha256 hex


def test_hash_independe_da_ordem_dos_militares():
    """Militares entram como conjunto: ordem não altera o hash."""
    frag = _frag()
    pernoites = [_pernoite()]
    users_ab = [_user(PostoGradEnum.CP, 'c'), _user(PostoGradEnum.CB, 'c')]
    users_ba = [_user(PostoGradEnum.CB, 'c'), _user(PostoGradEnum.CP, 'c')]

    assert gerar_hash_custos(frag, users_ab, pernoites) == gerar_hash_custos(
        frag, users_ba, pernoites
    )


def test_hash_ignora_militares_duplicados():
    """Militar repetido (mesmo p_g+sit) não altera a integridade."""
    frag = _frag()
    pernoites = [_pernoite()]
    unico = [_user(PostoGradEnum.CP, 'c')]
    duplicado = [_user(PostoGradEnum.CP, 'c'), _user(PostoGradEnum.CP, 'c')]

    assert gerar_hash_custos(frag, unico, pernoites) == gerar_hash_custos(
        frag, duplicado, pernoites
    )


def test_hash_independe_da_ordem_dos_pernoites():
    """Pernoites são ordenados internamente: ordem de entrada não importa."""
    frag = _frag()
    users = [_user()]
    p1 = _pernoite(id=1, data_ini=date(2026, 2, 1), data_fim=date(2026, 2, 3))
    p2 = _pernoite(id=2, data_ini=date(2026, 2, 3), data_fim=date(2026, 2, 5))

    assert gerar_hash_custos(frag, users, [p1, p2]) == gerar_hash_custos(
        frag, users, [p2, p1]
    )


# --- gerar_hash_custos: sensibilidade a mudanças (detecção de drift) ---


def test_hash_muda_com_acrec_desloc():
    """Alterar acréscimo de deslocamento da missão muda o hash."""
    users = [_user()]
    pernoites = [_pernoite()]

    h_sem = gerar_hash_custos(_frag(False), users, pernoites)
    h_com = gerar_hash_custos(_frag(True), users, pernoites)

    assert h_sem != h_com


def test_hash_muda_com_situacao_do_militar():
    """Trocar sit ('c' -> 'g') muda o hash (custo é totalmente diferente)."""
    frag = _frag()
    pernoites = [_pernoite()]

    h_c = gerar_hash_custos(frag, [_user(sit='c')], pernoites)
    h_g = gerar_hash_custos(frag, [_user(sit='g')], pernoites)

    assert h_c != h_g


def test_hash_muda_com_posto_graduacao():
    """Trocar o posto/graduação muda o hash."""
    frag = _frag()
    pernoites = [_pernoite()]

    h_cp = gerar_hash_custos(frag, [_user(PostoGradEnum.CP)], pernoites)
    h_cb = gerar_hash_custos(frag, [_user(PostoGradEnum.CB)], pernoites)

    assert h_cp != h_cb


def test_hash_muda_com_datas_do_pernoite():
    """Alterar as datas de um pernoite muda o hash."""
    frag = _frag()
    users = [_user()]

    h_orig = gerar_hash_custos(frag, users, [_pernoite()])
    h_novo = gerar_hash_custos(
        frag, users, [_pernoite(data_fim=date(2026, 2, 10))]
    )

    assert h_orig != h_novo


def test_hash_muda_com_meia_diaria():
    """Alternar meia-diária muda o hash."""
    frag = _frag()
    users = [_user()]

    h_sem = gerar_hash_custos(frag, users, [_pernoite(meia_diaria=False)])
    h_com = gerar_hash_custos(frag, users, [_pernoite(meia_diaria=True)])

    assert h_sem != h_com


def test_hash_muda_com_cidade():
    """Trocar a cidade do pernoite (muda grupo) muda o hash."""
    frag = _frag()
    users = [_user()]

    h_sp = gerar_hash_custos(frag, users, [_pernoite(cidade_codigo=3550308)])
    h_out = gerar_hash_custos(frag, users, [_pernoite(cidade_codigo=9999999)])

    assert h_sp != h_out


def test_hash_muda_com_afastamento_e_regresso():
    """O hash v2 inclui `afast` e `regres`; o v1 os ignorava."""
    users, pernoites = [_user()], [_pernoite()]
    base = _frag()
    afast = CustoFragMisInput(acrec_desloc=False, afast=datetime(2026, 2, 1))
    regres = CustoFragMisInput(acrec_desloc=False, regres=datetime(2026, 2, 3))

    h = gerar_hash_custos(base, users, pernoites)

    assert gerar_hash_custos(afast, users, pernoites) != h
    assert gerar_hash_custos(regres, users, pernoites) != h
    assert hash_v1(afast, users, pernoites) == hash_v1(base, users, pernoites)


# --- avaliar_cache ---

PERNOITE_V2 = '2026-10-10', '2026-10-12'


def _entrada(users=(('cp', 'c'),), *, frag=None):
    return (
        frag or _frag(),
        [CustoUserFragInput(p_g=pg, sit=sit) for pg, sit in users],
        [pnt(1, *PERNOITE_V2)],
    )


def _cache_v2(caches, users=(('cp', 'c'),)):
    return calcular([pnt(1, *PERNOITE_V2)], list(users))


def _v1(*, hash_ok=True, frag=None, users=(('cp', 'c'),)):
    """Cache v1 do pernoite 1 (10 a 12/10/2026, São Paulo, 2 × 425)."""
    custos = {
        'pernoite_1': {'grupo_cid': 1, 'dias': 2, 'ac_desloc': 0},
        'totais_pg_sit': {},
        'total_dias': 2,
        'total_diarias': 2,
        'acrec_desloc_missao': 0,
    }
    for pg, sit in users:
        chave = chave_pg_sit(pg, sit)
        custos['pernoite_1'][chave] = {
            'grupo_pg': 3,
            'vals': [{'valor': 425.0, 'qtd': 2}],
            'subtotal': 850.0,
            'dias': 2,
            'diarias': 2,
            'referencia_ausente': False,
        }
        custos['totais_pg_sit'][chave] = {
            'total_valor': 850.0,
            'dias': 2,
            'diarias': 2,
            'referencia_ausente': False,
        }
    frag, users_in, pernoites = _entrada(users, frag=frag)
    custos['_input_hash'] = (
        hash_v1(frag, users_in, pernoites) if hash_ok else 'f' * 64
    )
    return custos


@pytest.mark.parametrize('vazio', [None, {}, 'invalido'])
def test_cache_vazio_sem_pernoites_e_ok_sem_cache(vazio):
    av = avaliar_cache(vazio, _frag(), [_user()], [], congelada=False)

    assert av == AvaliacaoCusto(None, 'ok', {'cp|c': 'ok'})


@pytest.mark.parametrize('vazio', [None, {}, 'invalido'])
def test_cache_vazio_com_pernoites_e_estrutura_invalida(vazio):
    av = avaliar_cache(
        vazio, _frag(), [_user()], [_pernoite()], congelada=False
    )

    assert av.cache is None
    assert av.situacao == 'estrutura_invalida'
    assert av.por_combinacao == {'cp|c': 'estrutura_invalida'}


def test_v1_viva_com_hash_certo_e_formula_anterior(caches):
    frag, users, pernoites = _entrada()

    av = avaliar_cache(_v1(), frag, users, pernoites, congelada=False)

    assert av.situacao == 'formula_anterior'
    assert av.por_combinacao == {'cp|c': 'formula_anterior'}
    assert av.cache.meta.origem == 'legado'
    assert av.cache.totais['cp|c'].total == Decimal('850.00')


def test_v1_congelada_e_ok(caches):
    frag, users, pernoites = _entrada()

    av = avaliar_cache(_v1(), frag, users, pernoites, congelada=True)

    assert av.situacao == 'ok'
    assert av.cache.totais['cp|c'].total == Decimal('850.00')


@pytest.mark.parametrize('congelada', [False, True])
def test_v1_com_hash_errado_e_dados_alterados(caches, congelada):
    frag, users, pernoites = _entrada()

    av = avaliar_cache(
        _v1(hash_ok=False), frag, users, pernoites, congelada=congelada
    )

    assert av.situacao == 'dados_alterados'
    assert av.cache is not None


def test_v1_drift_apos_editar_a_missao_e_dados_alterados(caches):
    frag, users, _ = _entrada()
    editados = [pnt(1, '2026-10-10', '2026-10-15')]

    av = avaliar_cache(_v1(), frag, users, editados, congelada=False)

    assert av.situacao == 'dados_alterados'


def test_legado_sem_metadados_converte(caches):
    """v1 completo sem `_input_hash` nem campos individuais novos."""
    custos = _v1()
    custos.pop('_input_hash')
    for bloco in (
        custos['pernoite_1']['pg_cp_sit_c'],
        custos['totais_pg_sit']['pg_cp_sit_c'],
    ):
        for campo in ('dias', 'diarias', 'referencia_ausente'):
            bloco.pop(campo)
    frag, users, pernoites = _entrada()

    viva = avaliar_cache(custos, frag, users, pernoites, congelada=False)
    congelada = avaliar_cache(custos, frag, users, pernoites, congelada=True)

    assert viva.situacao == 'formula_anterior'
    assert congelada.situacao == 'ok'
    total = congelada.cache.totais['cp|c']
    assert (total.total, total.dias) == (Decimal('850.00'), 2)


def test_v1_incompleto_e_estrutura_invalida(caches):
    custos = _v1()
    custos['totais_pg_sit'].clear()
    frag, users, pernoites = _entrada()

    av = avaliar_cache(custos, frag, users, pernoites, congelada=True)

    assert av.cache is None
    assert av.situacao == 'estrutura_invalida'


def test_v2_valido_e_ok(caches):
    frag, users, pernoites = _entrada()

    av = avaliar_cache(
        _cache_v2(caches), frag, users, pernoites, congelada=False
    )

    assert av.situacao == 'ok'
    assert av.por_combinacao == {'cp|c': 'ok'}
    assert av.cache.dump() == _cache_v2(caches)


def test_v2_com_afast_alterado_e_dados_alterados(caches):
    _, users, pernoites = _entrada()
    frag = CustoFragMisInput(acrec_desloc=False, afast=datetime(2026, 10, 9))

    av = avaliar_cache(
        _cache_v2(caches), frag, users, pernoites, congelada=False
    )

    assert av.situacao == 'dados_alterados'
    assert av.por_combinacao == {'cp|c': 'dados_alterados'}


def test_v2_com_pernoite_estendido_e_dados_alterados(caches):
    frag, users, _ = _entrada()
    editados = [pnt(1, '2026-10-10', '2026-10-13')]

    av = avaliar_cache(
        _cache_v2(caches), frag, users, editados, congelada=True
    )

    assert av.situacao == 'dados_alterados'


def _como_versao_1(cache: dict) -> dict:
    cache = deepcopy(cache)
    cache['_meta']['versao_formula'] = 1
    return cache


def test_v2_de_versao_1_viva_e_formula_anterior(caches):
    frag, users, pernoites = _entrada()

    av = avaliar_cache(
        _como_versao_1(_cache_v2(caches)),
        frag,
        users,
        pernoites,
        congelada=False,
    )

    assert av.situacao == 'formula_anterior'


def test_v2_de_versao_1_congelada_e_ok(caches):
    frag, users, pernoites = _entrada()

    av = avaliar_cache(
        _como_versao_1(_cache_v2(caches)),
        frag,
        users,
        pernoites,
        congelada=True,
    )

    assert av.situacao == 'ok'


def test_v2_de_versao_1_com_dados_alterados_prevalece(caches):
    frag, users, _ = _entrada()
    editados = [pnt(1, '2026-10-10', '2026-10-13')]

    av = avaliar_cache(
        _como_versao_1(_cache_v2(caches)),
        frag,
        users,
        editados,
        congelada=False,
    )

    assert av.situacao == 'dados_alterados'


def test_combinacao_nova_sem_chave_so_ela_e_estrutura_invalida(caches):
    """Hash já refeito para os militares novos: só a nova combinação cai."""
    frag, users, pernoites = _entrada((('cp', 'c'), ('cb', 'c')))
    cache = _cache_v2(caches)
    cache['_meta']['input_hash'] = gerar_hash_custos(frag, users, pernoites)

    av = avaliar_cache(cache, frag, users, pernoites, congelada=False)

    assert av.por_combinacao == {
        'cb|c': 'estrutura_invalida',
        'cp|c': 'ok',
    }
    assert av.situacao == 'estrutura_invalida'
    assert av.cache is not None


def test_combinacao_nova_herda_dados_alterados_nas_demais(caches):
    """Sem refazer o hash, as demais combinações herdam a situação."""
    frag, users, pernoites = _entrada((('cp', 'c'), ('cb', 'c')))

    av = avaliar_cache(
        _cache_v2(caches), frag, users, pernoites, congelada=False
    )

    assert av.por_combinacao == {
        'cb|c': 'estrutura_invalida',
        'cp|c': 'dados_alterados',
    }
    assert av.situacao == 'estrutura_invalida'


def test_total_adulterado_a_mao_e_estrutura_invalida(caches):
    frag, users, pernoites = _entrada()
    cache = _cache_v2(caches)
    cache['totais']['cp|c']['total'] = '1.00'

    av = avaliar_cache(cache, frag, users, pernoites, congelada=False)

    assert av.cache is None
    assert av.situacao == 'estrutura_invalida'


def test_pernoite_sumido_com_totais_refeitos_e_estrutura_invalida(caches):
    """Hash confere, mas o cache não tem o pernoite da missão."""
    frag, users, pernoites = _entrada()
    cache = _cache_v2(caches)
    cache['pernoites'] = {}
    cache['totais']['cp|c'].update(total='0.00', dias=0, diarias='0.0')

    av = avaliar_cache(cache, frag, users, pernoites, congelada=False)

    assert av.situacao == 'estrutura_invalida'


def test_valor_absurdo_nao_levanta(caches):
    frag, users, pernoites = _entrada()
    cache = _cache_v2(caches)
    cache['totais']['cp|c']['total'] = '1E+400'

    av = avaliar_cache(cache, frag, users, pernoites, congelada=False)

    assert av.situacao == 'estrutura_invalida'


def test_v1_com_valor_absurdo_nao_levanta(caches):
    custos = _v1()
    custos['totais_pg_sit']['pg_cp_sit_c']['total_valor'] = 10**40
    frag, users, pernoites = _entrada()

    av = avaliar_cache(custos, frag, users, pernoites, congelada=False)

    assert av.situacao == 'estrutura_invalida'


DANOS_V1 = [
    'pernoite',
    'combinacao',
    'subtotal',
    'vals',
    'total_valor',
    'total_texto',
    'total_infinito',
    'total_nulo',
]


@pytest.mark.parametrize('dano', DANOS_V1)
@pytest.mark.parametrize('congelada', [False, True])
def test_v1_adulterado_e_estrutura_invalida(caches, dano, congelada):
    custos = _v1()
    bloco = custos['pernoite_1']['pg_cp_sit_c']
    total = custos['totais_pg_sit']['pg_cp_sit_c']
    if dano == 'pernoite':
        custos.pop('pernoite_1')
    elif dano == 'combinacao':
        custos['pernoite_1'].pop('pg_cp_sit_c')
    elif dano in {'subtotal', 'vals'}:
        bloco.pop(dano)
    elif dano == 'total_valor':
        total.pop('total_valor')
    else:
        total['total_valor'] = {
            'total_texto': 'oops',
            'total_infinito': float('inf'),
            'total_nulo': None,
        }[dano]
    frag, users, pernoites = _entrada()

    av = avaliar_cache(custos, frag, users, pernoites, congelada=congelada)

    assert av.cache is None
    assert av.situacao == 'estrutura_invalida'
    assert av.por_combinacao == {'cp|c': 'estrutura_invalida'}


DANOS_V2 = [
    'pernoite',
    'combinacao',
    'subtotal',
    'total_ausente',
    'total_texto',
    'total_infinito',
    'total_nulo',
    'subtotal_texto',
    'subtotal_infinito',
    'subtotal_nulo',
]


@pytest.mark.parametrize('dano', DANOS_V2)
def test_v2_adulterado_e_estrutura_invalida(caches, dano):
    frag, users, pernoites = _entrada()
    cache = _cache_v2(caches)
    pnt1 = cache['pernoites']['1']
    comb = pnt1['combinacoes']['cp|c']
    total = cache['totais']['cp|c']
    if dano == 'pernoite':
        cache['pernoites'].pop('1')
    elif dano == 'combinacao':
        pnt1['combinacoes'].pop('cp|c')
    elif dano == 'subtotal':
        comb.pop('subtotal')
    elif dano == 'total_ausente':
        total.pop('total')
    elif dano.startswith('total_'):
        total['total'] = {
            'total_texto': 'oops',
            'total_infinito': float('inf'),
            'total_nulo': None,
        }[dano]
    else:
        comb['subtotal'] = {
            'subtotal_texto': 'oops',
            'subtotal_infinito': float('inf'),
            'subtotal_nulo': None,
        }[dano]

    av = avaliar_cache(cache, frag, users, pernoites, congelada=False)

    assert av.cache is None
    assert av.situacao == 'estrutura_invalida'
    assert av.por_combinacao == {'cp|c': 'estrutura_invalida'}


# --- comparar_com_calculo ---


def _modelo(cache: dict) -> CacheMissaoV2:
    return CacheMissaoV2.model_validate(cache)


def _com_diaria_de(valor: str, caches):
    """Recalcula o pernoite com a diária (3, 1) trocada por outra."""
    nova = DiariaValor(
        grupo_pg=3,
        grupo_cid=1,
        valor=Decimal(valor),
        data_inicio=date(2025, 1, 1),
        data_fim=None,
    )
    nova.id = 99
    caches['valores'][(3, 1)] = [nova]
    return calcular([pnt(1, *PERNOITE_V2)], [('cp', 'c')])


def test_comparar_caches_iguais_nao_tem_divergencia(caches):
    gravado = _modelo(_cache_v2(caches))

    assert comparar_com_calculo(gravado, _modelo(_cache_v2(caches))) == []


def test_comparar_ignora_calculado_em_e_origem(caches):
    gravado = _modelo(_cache_v2(caches))
    outro = _cache_v2(caches)
    outro['_meta'].update(
        calculado_em=datetime(2027, 1, 1, tzinfo=AGORA.tzinfo),
        origem='tarifa',
    )

    assert comparar_com_calculo(gravado, _modelo(outro)) == []


def test_comparar_linha_alterada_cita_pernoite_e_data(caches):
    gravado = _modelo(_cache_v2(caches))
    fresco = _modelo(_com_diaria_de('430.00', caches))

    assert comparar_com_calculo(gravado, fresco) == [
        'pernoite 1, cp|c: linha 10/10/2026 diverge',
        'pernoite 1, cp|c: linha 11/10/2026 diverge',
        'combinação cp|c: total gravado 850.00, calculado 860.00',
    ]


def test_comparar_versao_da_formula(caches):
    gravado = _modelo(_como_versao_1(_cache_v2(caches)))

    assert comparar_com_calculo(gravado, _modelo(_cache_v2(caches))) == [
        'versão da fórmula 1, atual 2'
    ]


def test_comparar_hash_diferente(caches):
    outro = _cache_v2(caches)
    outro['_meta']['input_hash'] = '0' * 64

    assert comparar_com_calculo(
        _modelo(outro), _modelo(_cache_v2(caches))
    ) == ['dados da missão diferem do cálculo']


def test_comparar_pernoite_ausente_de_um_dos_lados(caches):
    um = _modelo(_cache_v2(caches))
    dois = _modelo(
        calcular(
            [pnt(1, *PERNOITE_V2), pnt(2, '2026-10-12', '2026-10-13')],
            [('cp', 'c')],
        )
    )

    assert comparar_com_calculo(um, dois) == [
        'dados da missão diferem do cálculo',
        'pernoite 2 ausente no gravado',
        'combinação cp|c: total gravado 850.00, calculado 1275.00',
        'combinação cp|c: dias gravado 2, calculado 3',
        'combinação cp|c: diárias gravado 2.0, calculado 3.0',
    ]
    assert comparar_com_calculo(dois, um)[1] == (
        'pernoite 2 ausente no cálculo'
    )


def test_comparar_limita_a_20_mensagens(caches):
    longo = [pnt(1, '2026-10-01', '2026-10-31')]
    gravado = _modelo(calcular(longo, [('cp', 'c')]))
    _com_diaria_de('430.00', caches)
    fresco = _modelo(calcular(longo, [('cp', 'c')]))

    assert len(comparar_com_calculo(gravado, fresco)) == 20


def test_comparar_legado_compara_subtotais_sem_linhas(caches):
    frag, users, pernoites = _entrada()
    convertido = avaliar_cache(
        _v1(), frag, users, pernoites, congelada=False
    ).cache
    fresco = _modelo(_cache_v2(caches))

    assert comparar_com_calculo(convertido, fresco) == [
        'versão da fórmula 1, atual 2'
    ]

    caro = _modelo(_com_diaria_de('430.00', caches))
    assert comparar_com_calculo(convertido, caro) == [
        'versão da fórmula 1, atual 2',
        'pernoite 1, cp|c: subtotal gravado 850.00, calculado 860.00',
        'combinação cp|c: total gravado 850.00, calculado 860.00',
    ]


# --- rodada de correção 1 ---


def test_v2_com_pernoite_acrescentado_e_dados_alterados(caches):
    frag, users, _ = _entrada()
    novos = [pnt(1, *PERNOITE_V2), pnt(2, '2026-10-12', '2026-10-13')]

    av = avaliar_cache(_cache_v2(caches), frag, users, novos, congelada=False)

    assert av.situacao == 'dados_alterados'
    assert av.cache is not None


def test_v2_com_pernoite_removido_e_dados_alterados(caches):
    frag, users, _ = _entrada()
    gravado = calcular(
        [pnt(1, *PERNOITE_V2), pnt(2, '2026-10-12', '2026-10-13')],
        [('cp', 'c')],
    )

    av = avaliar_cache(
        gravado, frag, users, [pnt(1, *PERNOITE_V2)], congelada=True
    )

    assert av.situacao == 'dados_alterados'
    assert av.cache is not None


def test_comparar_grupo_cid_padrao(caches):
    sem_grupo = [pnt(1, *PERNOITE_V2, cidade=CIDADE_SEM_GRUPO)]
    gravado = _modelo(calcular(sem_grupo, [('cp', 'c')]))
    caches['grupos_cidade'][CIDADE_SEM_GRUPO] = 3
    fresco = _modelo(calcular(sem_grupo, [('cp', 'c')]))

    assert comparar_com_calculo(gravado, fresco) == [
        'pernoite 1: grupo da cidade padrão gravado True, calculado False'
    ]


def test_comparar_grupo_pg_da_combinacao(caches):
    gravado = _modelo(_cache_v2(caches))
    caches['grupos_pg']['cp'] = 4
    fresco = _modelo(_cache_v2(caches))

    assert (
        'pernoite 1, cp|c: grupo do posto gravado 3, calculado 4'
        in comparar_com_calculo(gravado, fresco)
    )


def test_comparar_legado_nao_acusa_grupo_cid_padrao(caches):
    frag, users, pernoites = _entrada()
    convertido = avaliar_cache(
        _v1(), frag, users, pernoites, congelada=False
    ).cache

    mensagens = comparar_com_calculo(convertido, _modelo(_cache_v2(caches)))

    assert not any('padrão' in m for m in mensagens)
