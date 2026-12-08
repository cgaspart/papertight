# Changelog

## v0.1.0 - 2026-12-08

### Added
- Initial public AGPL-3.0 open-source release of papertight.
- Local-first default configuration (`.env.example` pre-configured for Ollama + Docling CPU OCR + Harrier embeddings via `llama.cpp`, with `host.docker.internal:host-gateway` mapped for Linux Docker hosts).
- Configurable OpenAI-compatible LLM backend (`LLM_BASE_URL`, `LLM_API_KEY`, `CHAT_MODEL`, `EXTRACT_MODEL`, `TRANSLATE_MODEL`, `LLM_REASONING`, `LLM_PROVIDER_JSON`) supporting Ollama, vLLM, OpenRouter, and OpenAI.
- Optional local CPU OCR via Docling (`LOCAL_OCR=on`) for scanned PDFs and photos without renting external GPUs.
- Embedded Factur-X and ZUGFeRD XML e-invoice parsing (`classeur/readers/einvoice.py`).
- Standard SMTP outbound mail support (`SMTP_HOST`, `SMTP_PORT`, `SMTP_USER`, `SMTP_PASS`, `SMTP_TLS`) alongside Resend, with configurable `MAIL_FROM` and `MAIL_REPLY_TO`.
- Invite-only default (`ALLOW_SIGNUPS=off`) and `/api/auth/config` so self-hosted UI only shows configured sign-in methods.
- Ready-to-run self-hosted `docker-compose.yml` with opt-in profiles (`gpu-ocr`, `mail-in`, `mcp`, `xlsx-sandbox`, `backup`) and `docker-compose.dev.yml` for local development.
- GitHub Actions CI covering frontend lint/build/tests, backend pytest with PostgreSQL + pgvector, and Docker image build verification.
- Top-of-README citation-click demo GIF (`docs/screenshots/citation-demo.gif`), 100% local quick start guide, hosted vs. self-hosted comparison, FAQ, and OCI image labels.

### Security
- Replaced third-party non-OSI UI components with clean in-house AGPL-3.0 components.
- Defaulted telemetry to off (`DEMO_TELEMETRY=off`, `TELEMETRY_FULL_TEAMS=""`) and expanded credential scrubbing.
- Hardened Google OAuth sign-up linking, static HTML serving, XLSX sandbox ZIP/formula validation, OAuth SSRF/scope checks, DKIM domain binding, and Postgres sandbox privileges.
- `OPENROUTER_API_KEY` is only ever sent to OpenRouter; other endpoints use `LLM_API_KEY`.
- `LLM_PROVIDER_JSON` is merged over the default routing, so zero data retention stays on unless overridden explicitly.
- Each Compose service receives only the variables it uses (no blanket `env_file`), so secrets never reach the public mail service or the parsing workers.
- `FORWARDED_ALLOW_IPS` trusts the Docker bridge range by default, so per-IP limits see real client addresses behind a host proxy.
- The app refuses to start on the default Postgres superuser password once `PUBLIC_HOSTS` is set.

### Fixed
- The schema creates the `classeur_app` login before granting to it, so a fresh PostgreSQL server no longer fails on the first start.
- Off OpenRouter, chat and extraction wait for `CHAT_MODEL` instead of sending OpenRouter model ids to the endpoint.
- `APP_URL` now drives invite, password reset, Google redirect and OAuth issuer URLs.
- SMTP mail carries `Date` and `Message-ID` headers.
- The image ships the tests (the demo seeder runs with plain Compose), and the development overlay installs pytest.
- Python dependencies are pinned.
