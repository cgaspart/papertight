# Changelog

## Unreleased

### Added
- Initial public AGPL-3.0 open-source release of papertight.
- Configurable OpenAI-compatible LLM backend (`LLM_BASE_URL`, `LLM_API_KEY`, `CHAT_MODEL`, `EXTRACT_MODEL`, `TRANSLATE_MODEL`, `LLM_REASONING`, `LLM_PROVIDER_JSON`) supporting OpenRouter, OpenAI, Ollama, and vLLM.
- Optional local CPU OCR via Docling (`LOCAL_OCR=on`) for scanned PDFs and photos without renting external GPUs.
- Standard SMTP outbound mail support (`SMTP_HOST`, `SMTP_PORT`, `SMTP_USER`, `SMTP_PASS`, `SMTP_TLS`) alongside Resend, with configurable `MAIL_FROM` and `MAIL_REPLY_TO`.
- Invite-only default (`ALLOW_SIGNUPS=off`) and `/api/auth/config` so self-hosted UI only shows configured sign-in methods.
- Ready-to-run self-hosted `docker-compose.yml` with opt-in profiles (`gpu-ocr`, `mail-in`, `mcp`, `xlsx-sandbox`, `backup`) and `docker-compose.dev.yml` for local development.
- GitHub Actions CI covering frontend lint/build/tests, backend pytest with PostgreSQL + pgvector, and Docker image build verification.

### Security
- Replaced third-party non-OSI UI components with clean in-house AGPL-3.0 components.
- Defaulted telemetry to off (`DEMO_TELEMETRY=off`, `TELEMETRY_FULL_TEAMS=""`) and expanded credential scrubbing.
- Hardened Google OAuth sign-up linking, static HTML serving, XLSX sandbox ZIP/formula validation, OAuth SSRF/scope checks, DKIM domain binding, and Postgres sandbox privileges.
