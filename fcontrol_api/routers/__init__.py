from fastapi import APIRouter

from fcontrol_api.routers import (
    admin,
    admin_cleanup,
    aeromedica,
    auth,
    cegep,
    cities,
    config,
    estatistica,
    feedbacks,
    funcoes,
    indisp,
    instrucao,
    inteligencia,
    logs,
    mcp_tokens,
    notificacoes,
    ops,
    organizacoes,
    postos,
    projetos,
    security,
    seg_voo,
    storage,
    tenants,
    users,
)

router = APIRouter()
router.include_router(admin.router)
router.include_router(admin_cleanup.router)
router.include_router(aeromedica.router)
router.include_router(auth.router)
router.include_router(cegep.router)
router.include_router(cities.router)
router.include_router(config.router)
router.include_router(estatistica.router)
router.include_router(feedbacks.router)
router.include_router(funcoes.router)
router.include_router(indisp.router)
router.include_router(instrucao.router)
router.include_router(inteligencia.router)
router.include_router(logs.router)
router.include_router(mcp_tokens.router)
router.include_router(notificacoes.router)
router.include_router(ops.router)
router.include_router(organizacoes.router)
router.include_router(postos.router)
router.include_router(projetos.router)
router.include_router(security.router)
router.include_router(seg_voo.router)
router.include_router(storage.router)
router.include_router(tenants.router)
router.include_router(users.router)
