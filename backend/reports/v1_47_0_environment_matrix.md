# Automio V1.47.0 Pilot Environment Variable Matrix

## 1. Overview
This matrix documents every environment variable required for the isolated Pilot deployment across the API, WhatsApp Gateway, and Frontend tiers. In accordance with credential safety rules, values are specified by format and scope masks only; cleartext secrets are never recorded.

## 2. Backend API Service (`automio-pilot-api`)

| Variable Name | Mandatory? | Secret? | Expected Pilot Value / Format | Validation & Fail-Closed Behavior |
| :--- | :--- | :--- | :--- | :--- |
| `ENVIRONMENT` | Mandatory | NO | `pilot` or `staging` | Fails closed on test flags if set to `production`. |
| `APP_NAME` | Mandatory | NO | `Automio Pilot` | Descriptive application tag. |
| `API_VERSION` | Mandatory | NO | `v1` | URL version routing. |
| `DEBUG` | Mandatory | NO | `false` | Disables debug middleware and error stack traces. |
| `TESTING_MODE` | Mandatory | NO | `false` | Security guard: must be false in non-local environments. |
| `PILOT_SUPABASE_REF` | Mandatory | NO | `cigkoowywstooxwonvdk` | Validated by database guards. Rejects prod ref. |
| `APP_DATABASE_URL` | Mandatory | YES | `postgresql+asyncpg://automio_app:<pw>@aws-0-eu-central-1.pooler.supabase.com:6543/postgres` | Mandatory. Rejects superuser/postgres. Rejects prod ref. |
| `SCHEDULER_DATABASE_URL` | Mandatory | YES | `postgresql+asyncpg://automio_scheduler:<pw>@aws-0-eu-central-1.pooler.supabase.com:6543/postgres` | Mandatory for background discovery/poller. Never falls back to `APP_DATABASE_URL` or `MIGRATION_DATABASE_URL`. |
| `SECRET_KEY` | Mandatory | YES | High-entropy 64-char hex string | Validates JWT signatures and HMAC control tokens. |
| `ENCRYPTION_KEY` | Mandatory | YES | AES-256 base64-encoded key | Validates sensitive customer integration data. |
| `ALGORITHM` | Mandatory | NO | `HS256` | Cryptographic algorithm for session JWTs. |
| `ACCESS_TOKEN_EXPIRE_MINUTES` | Mandatory | NO | `15` | Short-lived access token window. |
| `REFRESH_TOKEN_EXPIRE_DAYS` | Mandatory | NO | `7` | Rotation-enforced refresh token expiration. |
| `REDIS_URL` | Mandatory | YES | `rediss://default:<pw>@automio-pilot-redis:6379/0` | Cache and deduplication database index. |
| `CELERY_BROKER_URL` | Mandatory | YES | `rediss://default:<pw>@automio-pilot-redis:6379/1` | Background task message queue broker. |
| `CELERY_RESULT_BACKEND` | Mandatory | YES | `rediss://default:<pw>@automio-pilot-redis:6379/2` | Background task result store. |
| `GEMINI_API_KEY` | Mandatory | YES | Valid Google AI Studio API key | Initialized at lifespan startup; enables RAG embeddings. |
| `GEMINI_MODEL` | Optional | NO | `gemini-2.5-flash` | LLM model for grounded generation. |
| `CORS_ORIGINS` | Mandatory | NO | `https://automio-pilot-frontend.vercel.app` | Whitelist for Vercel preview domain. Wildcard denied. |
| `RATE_LIMIT_PER_MINUTE` | Mandatory | NO | `60` | Ingress rate limiting on public endpoints. |
| `WA_GATEWAY_BASE_URL` | Mandatory | NO | `https://automio-pilot-whatsapp.onrender.com` | Destination URL for outbound WhatsApp message dispatch. |
| `WA_GATEWAY_API_KEY` | Mandatory | YES | Generated 32-char alphanumeric secret | Bearer token passed to WhatsApp Gateway `/sessions`. |
| `WHATSAPP_GATEWAY_CALLBACK_SECRET` | Mandatory | YES | Generated 32-char alphanumeric secret | Shared secret validating inbound gateway webhooks. |

> **Operator-Only Migration Credential (`MIGRATION_DATABASE_URL`):** Never configure `MIGRATION_DATABASE_URL` (`postgres`, port `5432`) inside long-lived `automio-pilot-api` or Celery containers. Supply it only in an isolated one-off migration job or operator CLI session when executing `python -m alembic upgrade head`. Live hosted Pilot Render service configuration remains **UNKNOWN** pending operator verification.

## 3. WhatsApp Gateway Service (`automio-pilot-whatsapp`)

| Variable Name | Mandatory? | Secret? | Expected Pilot Value / Format | Validation & Fail-Closed Behavior |
| :--- | :--- | :--- | :--- | :--- |
| `PORT` | Mandatory | NO | `3000` (or injected `$PORT`) | Server listen port. |
| `API_KEY` | Mandatory | YES | Matches API `WA_GATEWAY_API_KEY` | Authenticates incoming REST calls from Pilot API. |
| `CALLBACK_SECRET` | Mandatory | YES | Matches `WHATSAPP_GATEWAY_CALLBACK_SECRET` | Signs outbound webhook events to Pilot API. |
| `BACKEND_URL` | Mandatory | NO | `https://automio-pilot-api.onrender.com` | Target API destination for inbound webhook dispatch. |
| `WA_GATEWAY_DATABASE_URL` | Mandatory | YES | `postgresql://postgres.cigkoowywstooxwonvdk:<pw>@aws-0-eu-central-1.pooler.supabase.com:6543/postgres` | **Exclusive DB variable.** Fails closed if missing/empty. Rejects production reference `ccejhzadokkjssjiwmxt`. |
| `SESSION_ENCRYPTION_KEY` | Mandatory | YES | AES-256 base64-encoded key | Encrypts Signal session creds in database. |
| `SESSION_DIR` | Optional | NO | `./sessions` | Temporary local cache directory. |
| `LOG_LEVEL` | Optional | NO | `info` | Structured log verbosity. |

## 4. Frontend Preview Service (`automio-pilot-frontend`)

| Variable Name | Mandatory? | Secret? | Expected Pilot Value / Format | Validation & Fail-Closed Behavior |
| :--- | :--- | :--- | :--- | :--- |
| `VITE_API_URL` | Mandatory | NO | `https://automio-pilot-api.onrender.com` | Base URL for REST API calls. |
| `VITE_WS_URL` | Mandatory | NO | `wss://automio-pilot-api.onrender.com` | Base URL for real-time WebSocket events. |
| `VITE_TESTING_MODE` | Mandatory | NO | `false` | Disables mock authentication backdoors. |
