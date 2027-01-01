"""Regras de leitura da ficha, compartilhadas por todos os usuários."""

import hashlib
from pathlib import Path

from fcontrol_api.mcp_server.acesso import contexto

ARQUIVO = Path(__file__).with_name('regras_da_ficha.md')


def regras_atuais() -> tuple[str, str]:
    """Texto e versão (início do SHA-256 do arquivo)."""
    conteudo = ARQUIVO.read_bytes()

    return conteudo.decode(), hashlib.sha256(conteudo).hexdigest()[:8]


async def regras_da_ficha() -> dict:
    """Regras de leitura da ficha de voo e a versão delas.

    Leia antes de interpretar qualquer ficha de voo e siga o texto.
    """
    async with contexto('estatistica.etapas', 'view'):
        texto, versao = regras_atuais()

    return {'versao': versao, 'texto': texto}
