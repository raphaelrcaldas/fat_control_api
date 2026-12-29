"""Base global do OpenAPI, da qual os agentes de IA dependem."""

import json
import re
from collections import Counter

from fcontrol_api.app import app
from fcontrol_api.middlewares import PUBLIC_ROUTES

NOME_DE_FERRAMENTA = re.compile(r'[a-zA-Z0-9_-]{1,64}')
ERRO_REF = '#/components/schemas/ApiErrorResponse'


def _operacoes():
    return [
        (path, operacao)
        for path, metodos in app.openapi()['paths'].items()
        for operacao in metodos.values()
    ]


def test_operation_id_unico_e_valido_como_nome_de_ferramenta():
    ids = [operacao['operationId'] for _, operacao in _operacoes()]

    assert [i for i, vezes in Counter(ids).items() if vezes > 1] == []
    assert [i for i in ids if not NOME_DE_FERRAMENTA.fullmatch(i)] == []


def test_so_rota_publica_dispensa_bearer():
    sem_bearer = {
        path for path, operacao in _operacoes() if not operacao.get('security')
    }

    assert sem_bearer == {'/auth/authorize', '/auth/token'}
    assert sem_bearer <= PUBLIC_ROUTES


def test_erros_usam_o_formato_da_api():
    comuns = app.openapi()['components']['responses']

    for path, operacao in _operacoes():
        for codigo, resposta in operacao['responses'].items():
            if codigo.startswith('4'):
                nome = resposta.get('$ref', '').rsplit('/', 1)[-1]
                conteudo = comuns.get(nome, resposta)['content']
                schema = conteudo['application/json']['schema']
                assert schema == {'$ref': ERRO_REF}, (path, codigo)


def test_toda_referencia_existe():
    documento = app.openapi()
    refs = re.findall(r'"#/components/schemas/([^"]+)"', json.dumps(documento))

    assert set(refs) <= set(documento['components']['schemas'])
