"""Base global do OpenAPI, consumido também por agentes de IA.

Aqui fica só o que não pertence a uma rota: autenticação, erros comuns e
`operationId`. O detalhamento de cada rota é feito nela (ver "Documentação
da rota" em docs/ai/rules/backend.md).
"""

from typing import Any

from fastapi import FastAPI
from fastapi.routing import APIRoute

from fcontrol_api.middlewares import PUBLIC_ROUTES
from fcontrol_api.schemas.response import ApiErrorResponse

TITLE = 'FATCONTROL API'

DESCRIPTION = """
API de gestão operacional militar, multi-organização.

## Autenticação e organização ativa

- Envie `Authorization: Bearer <token>` em toda rota, salvo as públicas.
- O token identifica o usuário e a **organização ativa**. As permissões são
  as desse usuário nessa organização, e os dados operacionais são restritos
  a ela.
- Token sem organização ativa está no contexto "Sistema": rotas que dependem
  de uma organização respondem 400.
- `POST /auth/switch-org` troca a organização ativa e devolve um **novo
  token**; o anterior continua apontando para a organização antiga.

## Formato das respostas

- Sucesso em JSON: o conteúdo vem em `data`; `message` é opcional.
- Listas paginadas trazem também `total`, `page`, `per_page` e `pages`.
- Erro: `status` é `error`, `message` traz o motivo e `errors`, quando
  presente, os detalhes.

## Códigos em `message` nos erros 403

- `SCOPE_FORBIDDEN`: a rota exige um perfil que o usuário não tem na
  organização ativa. Repetir a chamada não resolve.
- `ORG_ACCESS_REVOKED`: o usuário perdeu o acesso à organização do token.
  Obtenha outro em `POST /auth/refresh_token`.
- `PASSWORD_CHANGE_REQUIRED`: o usuário precisa trocar a senha antes de usar
  a API.
- Outros textos descrevem a permissão que falta.
"""

SECURITY_SCHEME = 'bearerAuth'

# Declarados uma vez em `components.responses` e referenciados nas rotas:
# repetidos em cada uma, aumentariam o documento em cerca de 30%.
ERROS_COMUNS = {
    '401': 'Token ausente, inválido ou expirado, ou usuário não encontrado.',
    '403': (
        'Sem permissão na organização ativa, acesso à organização revogado, '
        'usuário inativo ou troca de senha pendente. O motivo vem em '
        '`message`.'
    ),
    '422': (
        'Entrada inválida. `errors` associa cada campo (ex.: `body.nome`, '
        '`query.page`) ao motivo.'
    ),
}


def generate_operation_id(route: APIRoute) -> str:
    """Módulo + função (ex.: `ops_om_list_ordens`).

    O módulo desambigua funções homônimas, e o resultado cabe nos 64
    caracteres que os provedores de IA aceitam em nome de ferramenta.
    """
    modulo = route.endpoint.__module__.partition('.routers.')[2]
    return f'{modulo}.{route.name}'.replace('.', '_')


def _erro(description: str) -> dict[str, Any]:
    return {
        'description': description,
        'content': {
            'application/json': {
                'schema': {'$ref': '#/components/schemas/ApiErrorResponse'}
            }
        },
    }


def _ref_erro(codigo: str) -> dict[str, str]:
    return {'$ref': f'#/components/responses/Erro{codigo}'}


def setup_openapi(app: FastAPI) -> None:
    """Completa o documento gerado pelo FastAPI.

    O Bearer é declarado aqui, e não com `HTTPBearer` nas rotas: quem valida
    o token é o middleware, e isto não deve acrescentar nada à requisição.
    """
    gerar = app.openapi

    def openapi() -> dict[str, Any]:
        if app.openapi_schema:
            return app.openapi_schema

        documento = gerar()
        componentes = documento.setdefault('components', {})
        componentes.setdefault('securitySchemes', {})[SECURITY_SCHEME] = {
            'type': 'http',
            'scheme': 'bearer',
            'bearerFormat': 'JWT',
        }

        componentes.setdefault('responses', {}).update({
            f'Erro{codigo}': _erro(descricao)
            for codigo, descricao in ERROS_COMUNS.items()
        })

        schemas = componentes.setdefault('schemas', {})
        erro = ApiErrorResponse.model_json_schema(
            mode='serialization',
            ref_template='#/components/schemas/{model}',
        )
        for nome, schema in erro.pop('$defs', {}).items():
            schemas.setdefault(nome, schema)
        schemas.setdefault('ApiErrorResponse', erro)

        for path, metodos in documento['paths'].items():
            publica = (path.rstrip('/') or '/') in PUBLIC_ROUTES
            for operacao in metodos.values():
                respostas = operacao['responses']
                # O 422 padrão do FastAPI não é o que a API devolve
                # (ver `validation_exception_handler`).
                if '422' in respostas:
                    respostas['422'] = _ref_erro('422')
                if publica:
                    continue
                operacao['security'] = [{SECURITY_SCHEME: []}]
                for codigo in ('401', '403'):
                    respostas.setdefault(codigo, _ref_erro(codigo))

        schemas.pop('HTTPValidationError', None)
        schemas.pop('ValidationError', None)
        return documento

    app.openapi = openapi
