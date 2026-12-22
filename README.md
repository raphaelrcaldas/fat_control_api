# FATCONTROL API

API REST multi-tenant (FastAPI) do FATCONTROL, consumida pelos frontends
`login`, `client` e `fatbird`. Porta 8000; documentação interativa em `/docs`.

## Como rodar

```bash
uv sync
podman compose up -d      # Postgres (:5432) e MinIO (:9000, console :9001)
uv run alembic upgrade head
uv run task run
uv run task test          # lint + pytest
```

> O `.env` também é lido pelo Alembic. **Confira para qual banco ele aponta antes
> de rodar qualquer migration**: ele pode apontar para produção.

Os testes sobem um PostgreSQL efêmero via **Testcontainers**, então o Podman
(ou Docker) precisa estar rodando. Uma rodada interrompida (Ctrl+C, processo
morto) deixa o container e o volume do Postgres para trás; para limpar, veja
"Depois de rodar" em `../docs/ai/playbooks/pytest.md`.

## Variáveis de ambiente

`.env` na raiz da `api/`. As credenciais locais estão em `docker-compose.yml`.

| Variável | Significado |
| --- | --- |
| `DATABASE_URL` | Banco, no formato `postgresql+asyncpg://...` |
| `SECRET_KEY`, `ALGORITHM` | Assinatura do JWT |
| `ACCESS_TOKEN_EXPIRE_MINUTES` | Duração do token |
| `FIRST_LOGIN_TOKEN_EXPIRE_MINUTES` | Duração do token de primeiro acesso (padrão 15) |
| `DEFAULT_USER_PASSWORD` | Senha do primeiro acesso |
| `FATLOGIN_URL`, `FATCONTROL_URL`, `FATBIRD_URL` | Origens permitidas no CORS |
| `ENV` | `development` localmente (padrão `production`) |
| `STORAGE_ENDPOINT`, `STORAGE_ACCESS_KEY`, `STORAGE_SECRET_KEY`, `STORAGE_SECURE`, `STORAGE_REGION` | Storage S3 (MinIO local). O bucket não é configuração: cada domínio o declara como constante no próprio router |
| `STORAGE_QUOTA_MB` | Cota declarada do storage |
| `PORTAL_API_KEY` | Portal da Transparência (opcional) |

## Deploy

Por CD, no push em `master`; nunca manual.
