from datetime import UTC, datetime
from decimal import Decimal

import pytest
from pydantic import ValidationError

from fcontrol_api.services.custos.formato import (
    CacheComissV2,
    CacheMissaoV2,
    LinhaV2,
    PernoiteV2,
    TotalCombinacaoV2,
    chave_combinacao,
    q,
)

AGORA = datetime(2026, 10, 12, 12, 0, tzinfo=UTC)


def _linha(
    data,
    tipo='diaria',
    base='335.00',
    fator='1',
    valor='335.00',
    tabela='diaria',
    ref_id=17,
):
    return {
        'data': data,
        'tipo': tipo,
        'base': base,
        'fator': fator,
        'valor': valor,
        'ref': {'tabela': tabela, 'id': ref_id},
    }


def _cache(**over):
    c = {
        '_meta': {
            'versao_formula': 2,
            'input_hash': 'h',
            'calculado_em': AGORA.isoformat(),
            'origem': 'edicao',
        },
        'pernoites': {
            '812': {
                'cidade': 2408102,
                'grupo_cid': 2,
                'grupo_cid_padrao': False,
                'data_ini': '2026-10-10',
                'data_fim': '2026-10-11',
                'meia_diaria': True,
                'acrescimo': '0.00',
                'combinacoes': {
                    '3s|c': {
                        'grupo_pg': 4,
                        'linhas': [
                            _linha('2026-10-10'),
                            _linha(
                                '2026-10-11',
                                tipo='meia_diaria',
                                fator='0.5',
                                valor='167.50',
                            ),
                        ],
                        'subtotal': '502.50',
                        'dias': 2,
                        'diarias': '1.5',
                    }
                },
            }
        },
        'totais': {
            '3s|c': {
                'total': '597.50',
                'dias': 2,
                'diarias': '1.5',
                'acrescimo_missao': '95.00',
            }
        },
    }
    c.update(over)
    return c


def test_cache_valido_roundtrip():
    cache = CacheMissaoV2.model_validate(_cache())
    dump = cache.dump()
    assert dump['_meta']['versao_formula'] == 2
    assert dump['totais']['3s|c']['total'] == '597.50'
    assert CacheMissaoV2.model_validate(dump) == cache


def test_chave_e_quantizacao():
    assert chave_combinacao('3s', 'c') == '3s|c'
    assert q(Decimal('167.505')) == Decimal('167.51')


@pytest.mark.parametrize(
    ('campo', 'valor'),
    [
        ('valor', '335.01'),  # valor != base × fator
        ('fator', '0.5'),  # fator incompatível com o tipo
        ('base', 'NaN'),
        ('valor', '-1.00'),
    ],
)
def test_linha_incoerente_rejeitada(campo, valor):
    linha = _linha('2026-10-10')
    linha[campo] = valor
    with pytest.raises(ValidationError):
        LinhaV2.model_validate(linha)


def test_gratificacao_exige_ref_soldo():
    with pytest.raises(ValidationError):
        LinhaV2.model_validate(
            _linha(
                '2026-10-10',
                tipo='gratificacao',
                base='8245.00',
                fator='0.02',
                valor='164.90',
                tabela='diaria',
            )
        )


def test_acrescimo_sem_data_nem_ref():
    LinhaV2.model_validate({
        'tipo': 'acrescimo_pernoite',
        'base': '95.00',
        'fator': '1',
        'valor': '95.00',
    })
    with pytest.raises(ValidationError):
        LinhaV2.model_validate({
            'tipo': 'acrescimo_pernoite',
            'data': '2026-10-10',
            'base': '95.00',
            'fator': '1',
            'valor': '95.00',
        })


def test_subtotal_divergente_rejeitado():
    c = _cache()
    c['pernoites']['812']['combinacoes']['3s|c']['subtotal'] = '500.00'
    with pytest.raises(ValidationError):
        CacheMissaoV2.model_validate(c)


def test_total_divergente_rejeitado():
    c = _cache()
    c['totais']['3s|c']['total'] = '600.00'
    with pytest.raises(ValidationError):
        CacheMissaoV2.model_validate(c)


def test_combinacao_ausente_em_pernoite_rejeitada():
    c = _cache()
    c['totais']['2t|g'] = {
        'total': '0.00',
        'dias': 0,
        'diarias': '0',
        'acrescimo_missao': '0.00',
    }
    with pytest.raises(ValidationError):
        CacheMissaoV2.model_validate(c)


def test_dias_e_diarias_conferem_com_linhas():
    c = _cache()
    c['pernoites']['812']['combinacoes']['3s|c']['dias'] = 3
    with pytest.raises(ValidationError):
        CacheMissaoV2.model_validate(c)


def test_campo_extra_rejeitado():
    with pytest.raises(ValidationError):
        CacheMissaoV2.model_validate(_cache(sobra=1))


def test_legado_sem_linhas_so_confere_total():
    c = _cache()
    c['_meta']['origem'] = 'legado'
    c['_meta']['versao_formula'] = 1
    comb = c['pernoites']['812']['combinacoes']['3s|c']
    comb['linhas'] = None
    comb['dias'] = 9  # legado preserva o que foi lido
    c['pernoites']['812']['grupo_cid_padrao'] = None
    cache = CacheMissaoV2.model_validate(c)
    assert cache.pernoites['812'].combinacoes['3s|c'].linhas is None


def test_linhas_none_fora_do_legado_rejeitado():
    c = _cache()
    c['pernoites']['812']['combinacoes']['3s|c']['linhas'] = None
    with pytest.raises(ValidationError):
        CacheMissaoV2.model_validate(c)


def _comiss(**campos):
    base = {
        'versao_formula': 2,
        'calculado_em': AGORA.isoformat(),
        'dias_comp': 3,
        'diarias_comp': '2.5',
        'vals_comp': '900.00',
        'modulo': False,
        'completude': 50.0,
        'missoes_count': 2,
        'cache_inconsistente': False,
        'contribuicoes': [
            {'missao_id': 1, 'dias': 2, 'diarias': '1.5', 'valor': '600.00'},
            {'missao_id': 2, 'dias': 1, 'diarias': '1.0', 'valor': '300.00'},
        ],
    }
    return base | campos


def test_cache_comiss_soma_contribuicoes():
    base = _comiss()
    CacheComissV2.model_validate(base)
    with pytest.raises(ValidationError):
        CacheComissV2.model_validate(base | {'vals_comp': '901.00'})
    with pytest.raises(ValidationError):
        CacheComissV2.model_validate(base | {'diarias_comp': '2.6'})
    with pytest.raises(ValidationError):
        CacheComissV2.model_validate(base | {'dias_comp': 4})


def test_cache_comiss_dinheiro_em_texto_sai_em_texto_canonico():
    cache = CacheComissV2.model_validate(
        _comiss(vals_comp='900', diarias_comp='2.50')
    )
    dump = cache.model_dump(mode='json')
    assert dump['vals_comp'] == '900.00'
    assert dump['diarias_comp'] == '2.5'
    assert dump['contribuicoes'][0]['valor'] == '600.00'
    assert dump['contribuicoes'][0]['diarias'] == '1.5'
    assert isinstance(dump['dias_comp'], int)
    assert isinstance(dump['completude'], float)
    assert dump['modulo'] is False
    assert dump['cache_inconsistente'] is False


def test_cache_comiss_soma_em_decimal_sem_erro_de_float():
    cache = CacheComissV2.model_validate(
        _comiss(
            vals_comp='0.30',
            diarias_comp='0.3',
            dias_comp=2,
            contribuicoes=[
                {'missao_id': 1, 'dias': 1, 'diarias': '0.1', 'valor': '0.10'},
                {'missao_id': 2, 'dias': 1, 'diarias': '0.2', 'valor': '0.20'},
            ],
        )
    )
    assert cache.vals_comp == Decimal('0.30')


@pytest.mark.parametrize(
    'campos',
    [
        {'vals_comp': 900.0},
        {'diarias_comp': 2.5},
        {'vals_comp': 900},
        {
            'contribuicoes': [
                {'missao_id': 1, 'dias': 2, 'diarias': '1.5', 'valor': 600.0},
                {'missao_id': 2, 'dias': 1, 'diarias': '1.0', 'valor': '300'},
            ]
        },
        {
            'contribuicoes': [
                {'missao_id': 1, 'dias': 2, 'diarias': 1.5, 'valor': '600'},
                {'missao_id': 2, 'dias': 1, 'diarias': '1.0', 'valor': '300'},
            ]
        },
    ],
)
def test_cache_comiss_rejeita_dinheiro_e_diarias_em_float(campos):
    with pytest.raises(ValidationError):
        CacheComissV2.model_validate(_comiss(**campos))


def test_dinheiro_sai_quantizado_a_centavos():
    c = _cache()
    comb = c['pernoites']['812']['combinacoes']['3s|c']
    comb['subtotal'] = Decimal('502.5')
    comb['diarias'] = Decimal('1.5')
    c['totais']['3s|c']['total'] = Decimal('597.5')
    c['totais']['3s|c']['acrescimo_missao'] = Decimal('95')
    dump = CacheMissaoV2.model_validate(c).dump()
    assert dump['totais']['3s|c']['total'] == '597.50'
    assert dump['totais']['3s|c']['acrescimo_missao'] == '95.00'
    assert dump['pernoites']['812']['combinacoes']['3s|c']['subtotal'] == (
        '502.50'
    )


@pytest.mark.parametrize(
    ('base', 'esperado'),
    [(Decimal('95'), '95.00'), (95.0, '95.00'), ('1E+2', '100.00')],
)
def test_linha_quantiza_dinheiro(base, esperado):
    dump = LinhaV2.model_validate({
        'tipo': 'acrescimo_pernoite',
        'base': base,
        'fator': '1',
        'valor': esperado,
    }).model_dump(mode='json')
    assert dump['base'] == esperado
    assert dump['valor'] == esperado


@pytest.mark.parametrize(
    ('diarias', 'esperado'),
    [(Decimal('0'), '0.0'), (Decimal('1'), '1.0'), ('1.5', '1.5')],
)
def test_diarias_quantizam_uma_casa(diarias, esperado):
    total = TotalCombinacaoV2(
        total=Decimal('95'),
        dias=0,
        diarias=diarias,
        acrescimo_missao='0',
    )
    dump = total.model_dump(mode='json')
    assert dump['diarias'] == esperado
    assert dump['total'] == '95.00'


def test_sem_pernoites_com_acrescimo_rejeitado():
    c = _cache()
    c['pernoites'] = {}
    c['totais'] = {
        '3s|c': {
            'total': '95.00',
            'dias': 0,
            'diarias': '0.0',
            'acrescimo_missao': '95.00',
        }
    }
    with pytest.raises(ValidationError):
        CacheMissaoV2.model_validate(c)


def test_dias_do_total_divergente_rejeitado():
    c = _cache()
    c['totais']['3s|c']['dias'] = 3
    with pytest.raises(ValidationError):
        CacheMissaoV2.model_validate(c)


def test_diarias_do_total_divergente_rejeitado():
    c = _cache()
    c['totais']['3s|c']['diarias'] = '2.0'
    with pytest.raises(ValidationError):
        CacheMissaoV2.model_validate(c)


def test_total_divergente_no_legado_rejeitado():
    c = _cache()
    c['_meta']['origem'] = 'legado'
    c['pernoites']['812']['combinacoes']['3s|c']['linhas'] = None
    c['pernoites']['812']['grupo_cid_padrao'] = None
    c['totais']['3s|c']['total'] = '600.00'
    with pytest.raises(ValidationError):
        CacheMissaoV2.model_validate(c)


def test_linha_fora_do_periodo_rejeitada():
    c = _cache()
    linhas = c['pernoites']['812']['combinacoes']['3s|c']['linhas']
    linhas[1]['data'] = '2026-10-12'
    with pytest.raises(ValidationError):
        CacheMissaoV2.model_validate(c)


def test_pernoite_com_fim_antes_do_inicio_rejeitado():
    with pytest.raises(ValidationError):
        PernoiteV2.model_validate({
            'cidade': 2408102,
            'grupo_cid': 2,
            'grupo_cid_padrao': False,
            'data_ini': '2026-10-11',
            'data_fim': '2026-10-10',
            'meia_diaria': False,
            'acrescimo': '0.00',
            'combinacoes': {},
        })


def test_diaria_sem_ref_rejeitada():
    linha = _linha('2026-10-10')
    del linha['ref']
    with pytest.raises(ValidationError):
        LinhaV2.model_validate(linha)


def test_cache_comiss_missao_repetida_rejeitada():
    with pytest.raises(ValidationError):
        CacheComissV2.model_validate(
            _comiss(
                contribuicoes=[
                    {
                        'missao_id': 1,
                        'dias': 2,
                        'diarias': '1.5',
                        'valor': '600.00',
                    },
                    {
                        'missao_id': 1,
                        'dias': 1,
                        'diarias': '1.0',
                        'valor': '300.00',
                    },
                ]
            )
        )
