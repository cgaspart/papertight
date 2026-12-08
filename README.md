<p align="center">
  <a href="https://papertight.app"><img src="web/public/og.jpg" alt="papertight. Drop in your paperwork. Ask it anything." width="720"></a>
</p>

<h1 align="center">papertight</h1>

<p align="center">
  <strong>The open-source AI document workspace for freelancers and small businesses.</strong><br>
  Drop in invoices, contracts, bank statements, emails and scans. Ask anything, and every answer opens the exact line.
</p>

<p align="center">
  <a href="https://papertight.app"><img alt="Hosted version on papertight.app" src="https://img.shields.io/badge/hosted%20version-papertight.app-3b82f6"></a>
  <a href="https://papertight.app/demo"><img alt="Live demo, no sign-up" src="https://img.shields.io/badge/live%20demo-no%20sign--up-22c55e"></a>
  <a href="https://github.com/cgaspart/papertight/actions/workflows/ci.yml"><img alt="CI" src="https://github.com/cgaspart/papertight/actions/workflows/ci.yml/badge.svg"></a>
  <a href="LICENSE"><img alt="License: AGPL-3.0" src="https://img.shields.io/badge/license-AGPL--3.0-blue"></a>
</p>

<p align="center">
  <a href="https://papertight.app"><strong>Hosted version</strong></a> ·
  <a href="https://papertight.app/demo">Live demo</a> ·
  <a href="#quick-start">Self-host</a> ·
  <a href="#screenshots">Screenshots</a> ·
  <a href="#architecture">Architecture</a> ·
  <a href="#faq">FAQ</a>
</p>

> [!TIP]
> **Rather not run a server?** The hosted version is available at **[papertight.app](https://papertight.app)**: the same papertight, run for you in the EU, with updates, backups, GPU OCR and a personal mail-in address handled. Free to start, no card needed. Try the [live demo](https://papertight.app/demo) first, no sign-up required.

papertight is an open-source, self-hosted document workspace. Upload invoices, bank statements, contracts, emails, spreadsheets and scans. It reads them into structured records you can browse and query, links bank payments to invoices, builds downloadable Excel reconciliations, and answers questions with one-click citations back to the original passages. It runs on your own server with Docker Compose, and can run fully local (CPU OCR, local embeddings, and a local LLM through Ollama or vLLM).

![The papertight home screen with a file drop target, chat prompt, and recently added documents](docs/screenshots/home.png)

## What you can do

- **Bring your files together.** Search filenames and text inside files, including scanned pages once OCR finishes. Open a matching passage directly, even inside an email attachment. Narrow results by folder, year, and month. Uploading the same bytes twice in one team reuses the existing document.
- **See who dealt with whom.** In **Who I am**, add your name, companies, aliases, and identifiers (VAT, SIREN, IBAN, domains). papertight uses that information to distinguish sent vs. received documents and build a profile per client or supplier.
- **Trace payments.** Open an invoice or receipt to see matched bank statement lines and the remaining balance. Confirm all or part of a payment against a bank line, including cross-currency transfers, or undo a confirmation. Each source keeps its original currency.
- **Ask questions with verifiable citations.** Ask "Which quotes have I sent?" or "Who still owes me money?" Click any numbered citation to open the exact document and highlighted passage.
- **Correct records safely.** Ask Chat to fix an amount, date, or counterparty, then review and apply the proposal. The **Your corrections** screen lets you undo changes and inspect corrections that no longer match a re-read document.
- **Export Excel workbooks from chat.** Generate downloadable `.xlsx` expense reconciliations and P&Ls with live Excel formulas, checks, and links back to each source document.
- **Connect AI assistants (optional MCP).** Opt-in read-only OAuth MCP server so external clients (such as Claude or ChatGPT) can search your workspace.

### Supported files

- **Documents**: PDFs, Word (`.docx`), Apple Pages (`.pages`), PowerPoint (`.pptx`), HTML, Markdown, plain text, plus embedded Factur-X and ZUGFeRD XML inside PDFs.
- **Data**: Excel (`.xlsx`, `.xlsm`, `.xls`), CSV, and JSON.
- **Mail**: EML messages and MBOX archives, with supported attachments filed automatically.
- **Scans and images**: Scanned PDF pages without a text layer, PNG, JPEG, and WebP (via local CPU OCR or optional GPU OCR).

## Hosted or self-hosted?

| | [papertight.app](https://papertight.app) (hosted) | Self-hosted (this repository) |
|---|---|---|
| **Setup** | Sign up in a minute | Docker Compose on your own server |
| **Updates, backups, OCR** | Handled for you, GPU OCR included | You run them (CPU OCR works out of the box) |
| **Email in** | A personal `@in.papertight.app` address (paid plans) | Your own domain with the `mail-in` profile |
| **AI models** | Zero-data-retention models, included | Any OpenAI-compatible endpoint, including local Ollama or vLLM |
| **Where data lives** | Encrypted, hosted in the EU | Wherever you run it |
| **Price** | Free to start, no card | Free under AGPL-3.0, you pay your own server and LLM |

Both run the same core application: papertight.app adds hosting, billing and support around the code in this repository.

## Quick start

You need Docker with Compose.

```sh
git clone https://github.com/cgaspart/papertight.git
cd papertight
cp .env.example .env
```

Edit `.env` and set your LLM credentials (for example `OPENROUTER_API_KEY`, or `LLM_BASE_URL` + `LLM_API_KEY` + `CHAT_MODEL` for OpenAI, Ollama, or vLLM). Then start the stack:

```sh
docker compose up -d --build
```

Open [http://localhost:8000](http://localhost:8000). On first startup, the `embed` service downloads and converts the pinned `microsoft/harrier-oss-v1-0.6b` GGUF embedding model automatically.

### Create your admin account

Self-hosted installs are **invite-only by default** (`ALLOW_SIGNUPS=off`). Create a one-time invite link for your admin account, open the printed URL, and pick a password (at least 10 characters):

```sh
docker compose exec -T app python -m classeur.accounts invite "Admin" admin@example.com --admin
```

Omit `--admin` for a regular user. Each invite creates a new team by default; pass `--team TEAM_ID` to join an existing team (`python -m classeur.accounts list` shows team IDs).

### Try the sample workspace

To explore a pre-populated fictional workspace without needing an LLM key first, run the demo seeder against a disposable local instance:

```sh
docker compose exec -T app python -m tests.seed_demo
```

It prints a synthetic email and password and writes them to `/data/demo-seed.json`. Sign in and browse **Documents**, **Companies & people**, and bank statement invoice links.

## Screenshots

Captured from a local instance with synthetic sample data.

### Documents

![Document folders organized by type, with ready, waiting, and failed files](docs/screenshots/documents.png)

<details>
<summary>Invoice detail, bank reconciliation, and mobile layout</summary>

![A sample invoice with the PDF preview and extracted amounts side by side](docs/screenshots/invoice.png)

![Bank transactions with links to the matched invoices](docs/screenshots/bank-statement.png)

<img src="docs/screenshots/mobile.png" alt="The document library with bottom navigation on a phone" width="390">

</details>

### Chat with citations

![A chat answer about an invoice payment with numbered citations and two source cards](docs/screenshots/chat.png)

<details>
<summary>Company details and correction history</summary>

![A supplier's details, invoiced total, and paid invoice](docs/screenshots/company.png)

![Correction history with an undo action and a correction that no longer fits](docs/screenshots/corrections.png)

</details>

## Architecture

The React and TypeScript frontend talks to a Python 3.12 FastAPI app. PostgreSQL 17 with `pgvector` stores team-isolated records, jobs, and search vectors (enforced with row-level security). Original files live under `DATA_DIR/files`.

```mermaid
flowchart LR
    Web["React UI"] <-->|"JSON & NDJSON"| API["FastAPI"]
    API <-->|"Sessions, records, jobs"| DB[("PostgreSQL + pgvector")]
    API --> Files["Original files"]
    DB <-->|"Claim jobs & save results"| Workers["Parse, OCR & extract workers"]
    Files --> Workers
    Workers -->|"Scans (local CPU or GPU)"| OCR["Docling OCR / GPU OCR"]
    Workers -->|"Structured extraction"| LLM["OpenAI-compatible LLM"]
    API -->|"Chat & tool calls"| LLM
    DB <-->|"Index passages"| Indexer["Embedding worker"]
    Indexer --> Embed["Harrier via llama.cpp"]
    API -->|"Embed search query"| Embed
```

1. **Parse.** Uploads are stored by SHA-256 and queued. The `worker` extracts text, tables, and attachments into elements with page or sheet/row metadata.
2. **OCR.** With `LOCAL_OCR=on` (default in `.env.example`), scanned PDFs and photos are read locally on CPU via Docling. For high-volume scanning, enable the optional `gpu-ocr` profile (`PaddleOCR-VL`, `LightOnOCR`, or `olmOCR`).
3. **Extract and resolve.** The `extract` worker calls your configured LLM for structured records, facts, and parties. The resolver identifies counterparties, matches bank lines to invoices, and reapplies approved corrections.
4. **Index and answer.** The `embed-worker` embeds passages with Harrier via `llama.cpp`. Chat combines PostgreSQL full-text and vector retrieval with read-only team-scoped SQL and passage lookup.

The internal Python package and default database retain the original `classeur` name.

## Configuration

See [`.env.example`](.env.example) for the complete list of settings.

### LLM providers (OpenRouter, OpenAI, Ollama, vLLM)

papertight uses any OpenAI-compatible Chat Completions endpoint that supports structured JSON outputs and tool calling:

- **OpenRouter (default)**: set `OPENROUTER_API_KEY` (or `LLM_API_KEY`). Defaults to `deepseek/deepseek-v4.1-flash-1017` with zero-data-retention routing.
- **OpenAI**: set `LLM_BASE_URL=https://api.openai.com/v1`, `LLM_API_KEY=sk-...`, and `CHAT_MODEL=gpt-4.1-mini` (optionally `EXTRACT_MODEL`).
- **Ollama / local vLLM**: set `LLM_BASE_URL=http://host.docker.internal:11434/v1` and `CHAT_MODEL=<your-model>`. OpenRouter-specific routing parameters are omitted automatically when `LLM_BASE_URL` is not OpenRouter.

Off OpenRouter, `CHAT_MODEL` is required (chat and extraction wait until it is set), and `OPENROUTER_API_KEY` is never sent: use `LLM_API_KEY`. On OpenRouter, `LLM_PROVIDER_JSON` is merged over the default routing, so zero data retention stays on unless you override `zdr` or `data_collection` yourself.

### Optional modules (Docker Compose profiles)

- **Local vs. GPU OCR**: `LOCAL_OCR=on` works out of the box on CPU. To rent on-demand Vast.ai GPUs for heavy scan workloads, set `LOCAL_OCR=off`, `GPU_AUTOSCALE=on`, `GPU_MAX_PRICE`, `VAST_API_KEY`, and `RENTAL_SSH_KEY`, then run `docker compose --profile gpu-ocr up -d`.
- **Outbound email (SMTP or Resend)**: set `MAIL_FROM` plus either `SMTP_HOST`/`SMTP_PORT`/`SMTP_USER`/`SMTP_PASS` or `RESEND_API_KEY` to enable invite emails, password resets, and optional weekly/monthly digests (`WEEKLY_EMAIL_TEAMS`).
- **Inbound mail forwarding (`mail-in` profile)**: set `MAIL_IN_DOMAIN=in.example.com`, point an `A` record at your server with port 25 open, and run `docker compose --profile mail-in up -d`.
- **MCP server (`mcp` profile)**: set `MCP_ENABLED=on` and `SQL_SANDBOX_SECRET` (random 32+ char token) and run `docker compose --profile mcp up -d`.
- **Custom Excel sandbox (`xlsx-sandbox` profile)**: set `XLSX_SANDBOX=on` and run `docker compose --profile xlsx-sandbox up -d` (requires standard Docker kernel `sysctls`).
- **Encrypted S3 backups (`backup` profile)**: set `BACKUP_RECIPIENT` (an `age` public key) and `BACKUP_S3_*`, then run `docker compose --profile backup up -d`.
- **Public hosting**: replace `POSTGRES_PASSWORD`, `APP_DB_PASSWORD`, and `AGENT_DB_PASSWORD` with private random values (the app refuses to start on the defaults once `PUBLIC_HOSTS` is set), set `PUBLIC_HOSTS`, and terminate HTTPS at your reverse proxy. `FORWARDED_ALLOW_IPS` trusts `127.0.0.1` and the Docker bridge range by default, which covers a proxy on the host or in another container. Set `APP_URL` when links must use another scheme or port (for example `http://nas.local:8000`).
- **Secrets stay scoped**: Compose passes each service only the variables listed for it in `docker-compose.yml`, so a new setting must be added there to reach the containers.

## Development

Use the development overlay for live backend reloads and local Postgres port forwarding (`127.0.0.1:5433`):

```sh
docker compose -f docker-compose.yml -f docker-compose.dev.yml up -d --build
```

Run the Vite frontend dev server (Node.js 22+):

```sh
cd web
npm ci
npm run dev
```

Open [http://localhost:5173](http://localhost:5173). Vite proxies `/api` and `/admin` requests to FastAPI on port 8000.

### Tests

Frontend checks:

```sh
cd web
npm run lint
npm run build
npm test
```

Backend suite (against a disposable `classeur_test` database, with the development overlay, which installs pytest):

```sh
docker compose -f docker-compose.yml -f docker-compose.dev.yml exec -T worker python -m pytest -q tests
```

## FAQ

### What is papertight?
papertight is an AI document workspace for freelancers and small businesses. It reads invoices, quotes, contracts, receipts, bank statements, spreadsheets and emails, files them as structured records, matches bank payments to invoices, and answers questions in plain language with citations that open the exact passage.

### Is papertight open source?
Yes. The full application (backend, workers and web app) is released under the GNU AGPL-3.0 in this repository.

### Is there a hosted version?
Yes, at [papertight.app](https://papertight.app). It is free to start with no card, and runs the same core application, managed for you and hosted in the EU. A [live demo](https://papertight.app/demo) needs no sign-up.

### Can it run without sending documents to a cloud AI?
Yes. OCR (Docling on CPU) and search embeddings (Harrier through llama.cpp) already run locally. Point `LLM_BASE_URL` at Ollama or vLLM and no document leaves your server.

### How is it different from uploading files to ChatGPT or Claude?
A chat assistant works from the files you hand it in one conversation. papertight reads every document once and keeps it: each client and supplier gets a page, bank transfers are matched to invoices, corrections hold when documents are re-read, and every answer cites its source. You can also connect Claude, ChatGPT or another MCP client to your workspace, read-only.

### Which files does it read?
PDF, Word, Pages, PowerPoint, HTML, Markdown, text, Factur-X and ZUGFeRD e-invoices, Excel, CSV, JSON, EML and MBOX email (attachments included), and scanned PDFs or photos through OCR. See [Supported files](#supported-files).

### What do I need to self-host it?
Docker with Compose and an OpenAI-compatible LLM (OpenRouter, OpenAI, Ollama or vLLM). No GPU is needed: scans are read on CPU, and on-demand GPU OCR is optional.

## Further reading

- [JSON API reference](docs/api.md)
- [Admin telemetry guide](docs/demo-telemetry.md)
- [Synthetic hotel benchmark](docs/benchmark/2026-11-hotel-test-set.md)
- [Contributing](CONTRIBUTING.md) · [Security policy](SECURITY.md) · [Credits](CREDITS.md)

## License

papertight is licensed under the **GNU Affero General Public License v3.0** ([LICENSE](LICENSE)).

---

<p align="center">
  <a href="https://papertight.app"><strong>papertight.app</strong></a>, the hosted version ·
  <a href="https://papertight.app/demo">Live demo</a> ·
  <a href="https://www.producthunt.com/posts/papertight">Product Hunt</a> ·
  <a href="https://www.instagram.com/papertight/">Instagram</a>
</p>
<p align="center"><sub>papertight (papertight.app) is independent and not affiliated with papertight.com.</sub></p>
