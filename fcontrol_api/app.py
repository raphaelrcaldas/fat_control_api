# ruff: noqa: E402
# E402 desativado: imports são intercalados com chamadas a
# mark() para instrumentação de cold start (BOOT_PROFILE=1).
from fcontrol_api.utils.boot_profiler import mark

mark('app.py: import start')

from fastapi import FastAPI
from fastapi.exceptions import HTTPException, RequestValidationError
from fastapi.middleware.cors import CORSMiddleware

mark('app.py: fastapi imported')

from fcontrol_api import routers

mark('app.py: routers package imported')

from fcontrol_api.exceptions import (
    http_exception_handler,
    validation_exception_handler,
)
from fcontrol_api.mcp_server.sob_demanda import McpSobDemanda
from fcontrol_api.middlewares import middleware_stack

mark('app.py: middlewares imported')

from fcontrol_api.openapi import (
    DESCRIPTION,
    TITLE,
    generate_operation_id,
    setup_openapi,
)
from fcontrol_api.settings import Settings

mark('app.py: settings imported')


# Sem lifespan: removido deliberadamente para desacoplar o boot de
# dependências externas (storage/Supabase). Inicializações preguiçosas
# (ensure_bucket, _get_client, etc.) rodam na 1ª requisição que delas
# precisar — se o storage estiver fora no momento do deploy, a API ainda
# sobe e serve endpoints que não dependem dele. Ver services/storage.py.
app = FastAPI(
    title=TITLE,
    description=DESCRIPTION,
    generate_unique_id_function=generate_operation_id,
)

app.add_exception_handler(HTTPException, http_exception_handler)
app.add_exception_handler(RequestValidationError, validation_exception_handler)


for middleware in middleware_stack:
    app.middleware('http')(middleware)


app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        Settings().FATLOGIN_URL,
        Settings().FATCONTROL_URL,
        Settings().FATBIRD_URL,
        'http://localhost:4000',
    ],
    allow_credentials=True,
    allow_methods=['*'],
    allow_headers=['*'],
    # Permite ao browser ler o nome do arquivo em downloads (ex.: export
    # de etapas em Excel); sem isso o header nao e visivel cross-origin.
    expose_headers=['Content-Disposition'],
)

# Por último para ficar por fora de tudo: `/mcp` tem autenticação própria e
# não passa pelo CORS nem pelo JWT do login.
app.add_middleware(McpSobDemanda)

app.include_router(routers.router)
setup_openapi(app)

mark('app.py: app fully configured')
