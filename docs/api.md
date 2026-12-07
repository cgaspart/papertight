# papertight's JSON endpoints

What the React app in `web/` calls. Every example below is a real response, taken from the test database on
2026-11-25; the tests named in each section assert these shapes.

## Rules that hold everywhere

- **Session.** A cookie, `classeur_session` (`HttpOnly`, `SameSite=Lax`, 30 days, `Secure` unless the host is
  localhost). Send requests with `credentials: "same-origin"` (the `fetch` default). `POST /api/login`,
  `POST /api/login/app`, `POST /api/logout`, `POST /api/waitlist` and the two `/api/invite/{token}` routes are open; `POST /api/telemetry/browser`
  also accepts signed-out client-side error reports (while chat feedback and preview events require a session). Other app routes require a valid
  session and answer **401** `{"detail": "Not signed in"}` when it is missing. `POST /api/admin/telemetry/query`
  uses a separate HTTPS bearer credential described in [Admin telemetry](demo-telemetry.md).
- **Teams.** The server sets the signed-in person's team on its database connection, and the database shows that
  connection only that team's rows. Another team's document, entity, proposal or correction answers **404**, exactly
  like one that does not exist; lists hold only your team's rows.
- **Errors.** An error is `{"detail": "<one sentence>"}`, and `detail` is always a string you can show, with three
  exceptions the screen needs its own words for: a plain 404 says `"Not Found"`, and the two refusals made before any
  route runs, 400 (unknown host) and 403 (cross-site write), are plain text (`Invalid host header`,
  `Cross-site request refused`), not JSON. `PUT /api/identity` adds an `errors` list. 400 = unknown host,
  403 = cross-site write, 401 = not signed in, 404 = not found (or another team's), 409 = the thing is not in a state
  that allows it, 422 = the request is wrong.
- **Writes** (POST, PUT, DELETE) are refused with 403 when they come from another site: the `Origin` must be the
  address the request came to, port included, or one of `PUBLIC_HOSTS`. Another program on localhost is another site.
- **Numbers and dates.** Amounts are JSON numbers (`1234.56`), never converted between currencies. Dates are ISO 8601
  with a time zone (`"2026-11-20T00:00:00+00:00"`); a day is its first 10 characters.
- **What a guest never gets.** A document's raw error, a tool's raw output, a provider's or the database's error
  text, token counts and prices. An admin (`user.is_admin`) gets all of them.
- **Ids** are global across teams, so a team sees gaps in its own.
- **The Vite dev server** must forward `/api`, `/gpu`, `/admin`, and `/telemetry-browser.js` with the browser's `Host`
  header unchanged (`changeOrigin: false`, Vite's default): the app refuses any host that is not localhost or one of
  `PUBLIC_HOSTS`.

## Sign-in

### `GET /api/session`

Who is signed in. 401 when nobody is. Tests: `tests/test_signin.py`.

```json
{
  "user": {"id": 1, "name": "Camille", "email": "camille@example.com", "is_admin": false, "first_visit_done": false},
  "team": {"id": 2, "name": "Camille"},
  "corrections_enabled": true,
  "models": {"deepseek-1017": "DeepSeek-V4.1-Flash-1017", "deepseek": "DeepSeek-V4.1-Flash", "qwen": "Qwen3.8-27B"},
  "default_model": "deepseek-1017"
}
```

- `first_visit_done: false` → show the first-visit screen (who you are).
- `corrections_enabled: false` (`ALLOW_CORRECTIONS=off`) → the chat makes no Apply cards.
- `models` and `default_model` are what the old chat page's model menu showed. A guest's screen need not show them.
- `mail_in` (string): the person's own address for mailing documents in, `<16 hex>@<MAIL_IN_DOMAIN>`. Present only when
  `MAIL_IN_DOMAIN` is set, the team passes `MAIL_IN_TEAMS` (when set), and either `BILLING_ENABLED` is off or the
  team's effective plan is `essential` or `pro`, or the team is listed in `MAIL_IN_FREE_TEAMS`.
- `billing` (object): included only when `BILLING_ENABLED=on`. Contains `plan` (`"free" | "essential" | "pro"`),
  `source` (`"free" | "polar" | "override"`), `interval` (`"month" | "year" | null`), `status` (Polar subscription
  status or `"none"`), `cancel_at_period_end` (boolean), `current_period_end` (ISO timestamp or `null`),
  `override_until` (ISO timestamp or `null`), `has_portal` (boolean), `offer` (`"founding"` while the test-phase
  Founding plan is the only plan offered, else `null`), and `founding` (boolean, the live subscription is the Founding plan).
- `shared_team` (boolean): included as `true` only when the person's team has more than one member.
- `mcp_url` (string): the address to paste into an AI app, `<public base>/mcp`. Present only when `MCP_ENABLED=on` and
  the team passes `MCP_TEAMS` (when set); see [AI apps (MCP)](#ai-apps-mcp).
- `telemetry_enabled` (boolean): included for admin accounts only (`user.is_admin: true`), reflecting whether demo
  telemetry capture is active (`true` by default unless `DEMO_TELEMETRY=off`).

### `POST /api/session/first-visit`

Marks the first-visit screen as seen, for "Skip". (`PUT /api/identity` also marks it.) No body. Answers the session,
with `first_visit_done: true`.

### `POST /api/login`

```json
{"email": "Camille@Example.com", "password": "correct horse battery"}
```

200: the same body as `GET /api/session`, and the cookie. The address is matched in lower case.

```
401 {"detail": "Wrong email or password. After several wrong tries, wait 15 minutes."}
```

Every refusal is this same 401: a wrong password, an address nobody has, an invite not used yet, and an account that
is locked. The fifth wrong password in a row locks that account for 15 minutes, the right password included; the
answer does not say so, or a stranger could learn which addresses have an account by locking them.

When this browser came from an AI app's authorization or the Mac app's sign-in (below), the body also has `next`:
`/oauth/authorize?req=...` or `/auth/app/consent`. The app goes there with a full page load.

### Mac app sign-in (browser pages, then `POST /api/login/app`)

For papertight for Mac (`classeur/app_sign_in.py`, tests `tests/test_app_sign_in.py`). The app opens the system
browser on:

```
GET /auth/app?challenge=<S256 challenge>&state=<the app's state>
```

- `challenge` is `BASE64URL(SHA256(verifier))` without padding (RFC 7636 4.2): exactly 43 characters, one value.
  `state` is 1 to 512 characters, one value, given back as it came. Anything else: a 400 page ("This sign-in link is
  not complete. Start again from the app."), nothing started. 30 starts per address in 10 minutes, then a 429 page.
- 303 to `/auth/app/consent`, with the browser's flow in an `app_sign_in` cookie (`HttpOnly`, `SameSite=Lax`,
  `Path=/`, 10 minutes). The app's values stay on the server; only this browser's cookie leads to them.
- `GET /auth/app/consent`: signed out, 303 to `/sign-in`, the usual card (password or Google). Both come back here:
  `POST /api/login` answers `next: "/auth/app/consent"` and the Google callback redirects here. Signed in, the page
  asks "Sign in to papertight for Mac as camille@example.com?" with **Sign in** and **Cancel** (French when the
  visitor's language is). No script on the page; its CSP is
  `default-src 'none'; style-src 'unsafe-inline'; form-action 'self' app.papertight.mac:; frame-ancestors 'none'; base-uri 'none'`.
  No flow, or an ended one: a 400 page, "That sign-in has expired. Start again from the app."
- `POST /auth/app/consent` (the page's form: `action`, the form's own `csrf` token, the `account` it asked about):
  - Sign in: needs this browser's flow, its form token, and the same account signed in now (otherwise 303 back to the
    question, asked as whoever is signed in). Mints a code for that person and the flow's challenge, good once and
    for 60 seconds, then **303** to `app.papertight.mac:/auth?code=<code>&state=<state>`.
  - Cancel: **303** to `app.papertight.mac:/auth?error=cancelled&state=<state>`, no code made.
  - Each value is percent-encoded whole (RFC 3986 unreserved characters stay): `a b+c&d` goes back as `a%20b%2Bc%26d`.
    The address is fixed on the server (`app_sign_in.CALLBACK`), never taken from a request. Of two clicks at once, one
    gets the code; the other, a stale form, or no flow is the 400 "expired" page. Opening a link never approves.

```
POST /api/login/app
{"code": "<from the app's address>", "verifier": "<the app's PKCE verifier>"}
```

Open, like `POST /api/login`. A fresh code whose challenge is `BASE64URL(SHA256(verifier))` (the verifier 43 to 128
RFC 7636 characters) opens a session: 200 with the same body and `classeur_session` cookie as `POST /api/login`
(no `next`). The attempt uses the code up whatever its outcome, in one statement, so a code never opens two sessions
even when sent twice at once. Unknown, used, expired (over 60 seconds) or the wrong verifier:

```
401 {"detail": "That sign-in has expired. Start again from the app."}
```

A body missing `code` or `verifier` (`{}` included) is a 422, so the app can tell the route is there. Neither the code,
the verifier nor the flow's cookie is stored in the clear (hashes only) or logged.

### `POST /api/logout`

No body. 204, the session is ended and the cookie cleared. Works without a session too.

### `POST /api/account/delete`

Closes the signed-in person's account after checking their current password, ends all sessions, clears the cookie, and
purges their telemetry rows. If they are the only member of their team (`scope: "team"`), the entire workspace
(documents, extracted records, stored files no other team holds, and model login) is permanently erased too. In a
shared team (`scope: "user"`), only their login, sessions, invites, and waitlist entry are removed.

```json
{"password": "correct horse battery"}
```

200:

```json
{"status": "deleted", "scope": "team", "documents": 4, "files_deleted": 3}
```

```
403 {"detail": "Wrong password. After several wrong tries, wait 15 minutes."}
409 {"detail": "You are the only admin. Add another admin before closing this account."}
```

Five wrong passwords in a row lock the account for 15 minutes, sharing the same counter as `POST /api/login`.

### `GET /api/invite/{token}`

Who an invite link is for, to greet them ("Welcome, Camille"). The link the owner sends is
`https://<host>/invite/<token>`, so the app's route `/invite/:token` calls this.

```json
{"name": "Camille", "email": "camille@example.com"}
```

```
404 {"detail": "This invite link is no longer valid. Ask for a new one."}
```

404 for a link that was used, is older than 14 days, was replaced by a newer one, or never existed.

`name` is `""` for an invite the owner made from the waiting list: nobody typed a name for it, so the screen asks
the person for theirs.

### `POST /api/invite/{token}`

```json
{"password": "correct horse battery", "name": "Ana Morel"}
```

Sets the password, uses the invite up, ends the person's other sessions (a re-invite after a forgotten password) and
signs them in. 200: the same body as `GET /api/session`, and the cookie. `name` is needed only when the invite has
none (see above): it becomes the person's name and their team's. For anyone else it is ignored.

```
422 {"detail": "A password is at least 10 characters."}
422 {"detail": "Tell us your name."}
404 {"detail": "This invite link is no longer valid. Ask for a new one."}
```

A 422 leaves the link good.

### `POST /api/waitlist`

The landing page's "Get an invite" form (`tests/test_waitlist.py`). Open to anyone.

```json
{"email": "Ana@Hotel.example"}
```

204, no body, whether the address is new or already on the list. It is kept in lower case, once. The owner sees the
list on the admin page's People tab until the address is invited, and invites from there without typing a name; the
app's own database login can add to the list but not read it.

```
422 {"detail": "That does not look like an email address."}
429 {"detail": "Too many people asked just now. Try again in an hour."}
```

## Billing (Polar)

Available only when `BILLING_ENABLED=on` (404 otherwise, except `/api/webhooks/polar`).

### `POST /api/billing/checkout`

Starts a Polar checkout for the signed-in team. Refuses (`409`) if the team already has a live Polar subscription so
upgrades and downgrades go through the Customer Portal instead of creating a duplicate subscription.

```json
{"plan": "essential", "interval": "month"}
```

200: `{"url": "https://..."}`

`plan` may also be `"founding"` while `POLAR_PRODUCT_FOUNDING` is set (`interval` is ignored: the Founding plan is Pro,
billed yearly).

### `POST /api/billing/portal`

Creates a Polar Customer Portal session for the signed-in team (`409` if the team has no Polar customer yet).

200: `{"url": "https://..."}`

### `POST /api/billing/sync`

Reconciles the signed-in team's subscription state directly from Polar (called when returning from checkout at
`/me?billing=success&checkout_id=...`). Optional body: `{"checkout_id": "..."}`. Returns the updated `GET /api/session`
payload with `Cache-Control: no-store`.

### `POST /api/webhooks/polar`

Unauthenticated server-to-server webhook endpoint for Polar. Verifies Standard Webhooks HMAC signatures (`403` on
invalid signature, `413` over 256 KB, `503` when `POLAR_WEBHOOK_SECRET` is unset) and updates `team_billing`
idempotently.

429 once 200 addresses were added in the last hour, by everyone together.

## Documents

### `GET /api/documents?kind=`

Replaces `/`. Without `kind`: the files you added (not the files found inside them), newest first, 500 at most. With
`kind` (one of `kinds`): every document of that kind, files inside files included. The optional `limit` accepts 1 through 500, defaults to 500, and affects only the rows returned. Tests: `tests/test_app.py`.

```json
{
  "documents": [
    {"id": 4, "filename": "Bank statement, November.csv", "kind": "csv", "status": "done", "method": null,
     "error": null, "created_at": "2026-11-25T06:03:37.012283+00:00", "elements": 5,
     "type": "bank_statement", "direction": null},
    {"id": 3, "filename": "facture-117.pdf", "kind": "pdf", "status": "done", "method": null,
     "error": null, "created_at": "2026-11-25T06:03:37.009287+00:00", "elements": 5,
     "type": "invoice", "direction": "received", "occurred_at": "2026-11-20T00:00:00+00:00",
     "amount_gross": 1234.56, "currency": "EUR", "counterparty_name": "Lumen Studio SAS"},
    {"id": 2, "filename": "IMG_2041.jpg", "kind": null, "status": "failed", "method": null,
     "error": null, "created_at": "2026-11-25T06:03:36.982817+00:00", "elements": 0,
     "type": null, "direction": null},
    {"id": 1, "filename": "Quote, kitchen rewiring.txt", "kind": null, "status": "queued", "method": null,
     "error": null, "created_at": "2026-11-25T06:03:36.981525+00:00", "elements": 0,
     "type": null, "direction": null,
     "stage": "unboxing", "steps": ["unboxing", "connecting", "ready"], "progress": null,
     "stage_since": "2026-11-25T06:03:36.981525+00:00"}
  ],
  "kinds": ["csv", "pdf"],
  "types": ["bank_statement", "invoice"],
  "kind": null,
  "busy": true,
  "total": 4,
  "read": 2,
  "waiting_for_gpu": false,
  "waiting_for_llm": false
}
```

- `status`: `queued`, `parsing` (being read), `ocr` (a photo or a scan, waiting for or on the rented machine),
  `extracting` (the AI model is reading it), `done`, `failed`, `unsupported`.
- `stage`: where the reading is, for the screen (`classeur/stages.py`, tests `tests/test_stages.py`): `unboxing` (being
  opened), `warming` (waiting for the rented GPU to start), `in_line` (the GPU is reading another document first),
  `deep_read` (the GPU, or this machine's fallback reader, is reading every page), `connecting` (the AI model is
  reading it), `ready`, `failed`, `unsupported`.
- `steps`: the stages this document goes through, in order, for a list of steps; `first_glance` appears (always done)
  when the PDF's own text was read at once, so it can be asked about before the deep read. `in_line` is shown in
  `warming`'s place.
- `progress`: `{"done": 37, "total": 112}` pages during a GPU `deep_read`, else null.
- `stage_since`: when the current stage's job started waiting or running (for "3 min"), null once read.
- `busy`: refresh every 3 seconds while it is true, as the old page did. It is false when the only unfinished files
  wait for something that is not running (`waiting_for_gpu`: scans and no GPU; `waiting_for_llm`: no model key).
  Those two flags are the owner's to act on; a guest's screen can ignore them.
- `total` and `read`: the team's own files and how many are fully read ("14 documents read"), whatever `kind` is.
- `error` is null for a guest even when `status` is `failed`. For an admin it is the raw error.
- `kind` is null until the file has been looked at; `method` says how it was read (`docling`, `ocr:paddleocr-vl`, …).
  `kind` is the file's format. Show a guest what the document is instead:
- `type` and `direction` are those of the document's main record, its first record that is not a bank line: `invoice`,
  `credit_note`, `quote`, `receipt`, `contract`, `bank_statement`, `email`, … (free text, lower snake case) and `sent`,
  `received` or null. Both are null until the document has been read. Group folders by `type` and write the row's note
  from the two ("Invoice you sent").
- `occurred_at`, `amount_gross`, `currency` and `counterparty_name` are the same record's too: the document's own
  date, its total and who it is with ("Invoice you sent to Mme Lefèvre", `€2,208.00`). Each is null when the document
  has none (a bank statement has no total and nobody on the other side) and until it has been read. The example
  above shows them on one row only; every row has them.
- `types`: every `type` your team's documents have, files inside files included, in alphabetical order.

### `GET /api/archive`

Browse the team's top-level documents. An optional `q` (up to 255 characters) searches filenames and extracted text.
Filenames match a literal, case-insensitive substring. A passage matches when it contains all the search words in any
order, ignoring case. For example, `geothermal lease` finds a passage containing “lease for the geothermal system”.
Text becomes searchable as soon as parsing or OCR saves it. A match inside a nested attachment appears under its
top-level file, which counts once even when several passages match. Filter by `folder`
(`Invoices`, `Quotes`, `Statements`, `Contracts`, `Receipts`, or `Other`), `year`, and optionally `month`
(1 through 12, requires a year). Unfinished files appear in the unfiltered library and in filename and date searches.

Each row has the document-list fields plus `archive_date` (YYYY-MM-DD), `date_source` (`document` or `upload`),
and `match`. A content match includes a plain-text excerpt and its source, for example
`{"document_id": 8, "element_id": 21, "text": "The lease for the geothermal system expires in May."}`.
Open that passage at `/documents/8#e21`. The source document can be an attachment. A filename-only hit or a
request without a search returns `match: null`.
The archive uses the main record's date when available, then the UTC upload date. Rows are ordered newest first,
with descending document ID breaking ties. Pass the returned `next_cursor` with the same filters to get the next
page. A null cursor marks the end. `limit` defaults to 50 and accepts 1 through 100.

`total` counts every top-level document matching the current filters. `folders` counts matches for the search text,
and `periods` contains monthly counts within that search and folder, across all years. All counts cover the whole
selection, including rows on later pages.

### `POST /api/documents`

Replaces `/upload`. `multipart/form-data`, one or more parts named `files`.

```json
{"documents": [{"id": 1, "filename": "Quote, kitchen rewiring.txt", "created": true},
               {"id": 2, "filename": "IMG_2041.jpg", "created": true}]}
```

`created: false`: your team already has this exact file; `id` is the existing document, and if that one had failed
it is tried again. Count `created` for "3 files added".

### `POST /api/documents/{id}/retry`

For "Try again" on a failed document. No body. Not in the design's table: added because the button needs it.

```json
{"id": 2, "status": "queued"}
```

```
409 {"detail": "This document did not fail: there is nothing to try again."}
404 {"detail": "Not Found"}
```

### `DELETE /api/documents/{id}`

Deletes the document for good, with the files found inside it (an email's attachments) and everything memory built
from them: their text and vectors, records, facts and links, the chat corrections made on them, the companies and
people only they brought, and the names and numbers they alone added to others. Memory is rebuilt from the documents
left, with no model call, so **entity ids change** (as after a Who I am save). An attachment another email also
contains stays, filed under that email. The stored file goes too, unless another team holds the same bytes. Facts the person stated in the chat stay. No undo. `documents` counts the document
and its attachments. Tests: `tests/test_delete_document.py`.

```json
{"status": "deleted", "id": 4, "filename": "lumen.pdf", "documents": 1}
```

```
404 {"detail": "Not Found"}
```

### `GET /api/documents/{id}?lang=`

Replaces `/documents/{id}`. Optional `lang` (`en` or `fr`) localizes each record's `fields.summary` (and `fields.type_label` for custom record types) using extraction-time translations or cached database translations.

```json
{
  "document": {"id": 3, "parent_id": null, "filename": "facture-117.pdf", "mime": "application/pdf", "kind": "pdf",
               "method": null, "status": "done", "error": null, "created_at": "2026-11-25T06:03:37.009287+00:00",
               "is_pdf": true, "stage": "ready", "steps": ["unboxing", "connecting", "ready"], "progress": null,
               "stage_since": null},
  "parent": null,
  "children": [],
  "linked": [],
  "elements": [
    {"id": 1, "kind": "paragraph", "page": null, "locator": null, "method": null, "text": "line 1"}
  ],
  "records": [
    {"id": 1, "type": "invoice", "occurred_at": "2026-11-20T00:00:00+00:00", "direction": "received",
     "counterparty": 3, "own_entity": 2, "amount_net": 1028.8, "amount_tax": 205.76, "amount_gross": 1234.56,
     "currency": "EUR",
     "fields": {"number": "F-2026-117", "parties": ["Lumen Studio SAS"], "summary": "An invoice."},
     "sources": [2, 3, 5], "confidence": null,
     "counterparty_name": "Lumen Studio SAS", "counterparty_is_me": false, "own_name": "Atelier Exemple SARL"}
  ],
  "lines": [],
  "directed": ["invoice", "credit_note", "quote", "receipt", "email"]
}
```

- `parent`: `{"id", "filename"}` when this file was found inside another (an email's attachment).
- `children`: `[{"id", "filename", "status"}]`, the files found inside this one. `linked`:
  `[{"document_id", "filename"}]`, files found inside it that your team had already added.
- `elements`: every piece of text read from it, in order. `page` and `locator` say where; link a page of a PDF as
  `/api/files/{id}#page={page}` when `is_pdf`. An answer's citation `[e12]` is the element with `id` 12.
- `records`: what the document is (never the bank lines). `direction` is `sent`, `received` or null; a null on a
  `type` listed in `directed` means "direction unknown". `counterparty_is_me: true` means the record is between two
  of your own companies (`own_name` → `counterparty_name`). `fields.truncated: true` means only part of the document
  was read. `sources` are element ids.
- `lines`: a statement's bank lines, in date order:

```json
{"id": 3, "occurred_at": "2026-11-25T00:00:00+00:00", "direction": "sent", "amount_gross": -1234.56,
 "currency": "EUR", "fields": {"label": "VIR SEPA LUMEN STUDIO"}, "sources": [],
 "invoice_doc": 3, "invoice_number": "F-2026-117"}
```

  `invoices` lists the documents and invoice numbers linked to the line, including partial allocations.
  `invoice_doc` and `invoice_number` identify the first linked invoice for older clients.

### `GET /api/files/{id}`

Replaces `/files/{id}`: the original file. PDFs and PNG, JPEG and WebP images come back `inline` (use them in an
`<iframe>`, `<embed>` or `<img>`); everything else as an attachment, so a file can never run code in the page.

```
200  content-type: application/pdf
     content-disposition: inline; filename*=utf-8''Quote%20117.pdf
     x-content-type-options: nosniff
```

## Who I am

### `GET /api/identity`

Replaces `GET /me`. The person and their companies. Tests: `tests/test_entity_pages.py`,
`tests/test_own_companies.py`.

```json
{
  "entities": [
    {"id": 1, "kind": "person", "name": "Camille Exemple", "aliases": ["C. Exemple"], "owned_by": null,
     "identifiers": "email: camille@exemple.fr"},
    {"id": 2, "kind": "company", "name": "Atelier Exemple SARL", "aliases": [], "owned_by": "Camille Exemple",
     "identifiers": "siren: 987654321\nvat: FR45987654321"}
  ],
  "keys": ["siren", "siret", "eik", "vat", "iban", "email", "phone", "domain"]
}
```

- `identifiers` is text, one `key: value` per line, as the old form's box held it. `keys` are the keys a line may
  start with. Emails, IBANs, VAT numbers, international phone numbers and domains are also understood without a key.
- `owned_by` is the `name` of another entry in the list, or null.
- `id` is the entry's entity (`/api/entities/{id}`). **The ids change at every save.**

### `PUT /api/identity`

Replaces `POST /me`. **Takes the whole list.** An entry left out, or sent with an empty `name`, is removed. Saving
re-reads every document of the team against the new list (no AI call) and marks the first visit as done.

```json
{"entities": [
  {"kind": "person", "name": "Camille Exemple", "aliases": ["C. Exemple"], "identifiers": "camille@exemple.fr"},
  {"kind": "company", "name": "Atelier Exemple SARL", "identifiers": "siren: 987654321\nvat: FR45987654321",
   "owned_by": "Camille Exemple"}
]}
```

Per entry: `name` (required), `kind` (`company` by default, or `person`), `aliases` (a list, empty by default),
`identifiers` (text, empty by default), `owned_by` (null by default).

200: the same body as `GET /api/identity`, plus `"conflicts": 0`, the number of the team's corrections that no
longer fit after the re-read. When it is not 0, point to the Corrections screen.

```json
422 {"detail": "Some identifier lines could not be read. Nothing was saved.",
     "errors": ["Atelier Exemple SARL: \"siren: 12345\" (SIREN needs 9 digits or 14 for SIRET)"]}
```

## Home

### `GET /api/overview?lang=`

What the documents add up to, for Home: the invoices you sent in the last 12 months (this month included), how much
of them was paid, the ones still waiting, and the dates that come next. Optional `lang` (`en` or `fr`) localizes
`upcoming` titles and descriptions using extraction-time translations or cached database translations. Tests: `tests/test_overview.py`, `tests/test_translate.py`.

```json
{
  "since": "2025-12-01",
  "totals": [{"currency": "EUR", "invoiced": 3148.0, "paid": 940.0}],
  "months": [{"month": "2025-12", "invoiced": 0, "paid": 0},
             {"month": "2026-09", "invoiced": 940.0, "paid": 940.0},
             {"month": "2026-10", "invoiced": 2208.0, "paid": 0},
             {"month": "2026-11", "invoiced": 0, "paid": 0}],
  "waiting": [{"id": 20, "document_id": 6, "occurred_at": "2026-10-21T00:00:00+00:00", "amount_gross": 2208.0,
               "remaining_amount": 2208.0, "currency": "EUR", "number": "2026-031", "counterparty": 8, "counterparty_name": "Mme Lefèvre"}],
  "upcoming": [{"id": 5, "predicate": "quote_valid_until", "title": "Kitchen rewiring quote expires",
                "description": "Quote 2026-044 (€2,208.00) can be accepted until then.",
                "value": "Quote 2026-044 (€2,208.00) can be accepted until then.",
                "happens_at": "2026-12-05T00:00:00+00:00", "source": 19, "document_id": 5,
                "who": 8, "who_name": "Mme Lefèvre"}],
  "statements": true
}
```

- What counts: records of type `invoice` with direction `sent`, a total and a currency, dated from `since` (the first
  day of the month eleven months back) to the end of this month. An invoice between two of your own companies is left
  out, and so are credit notes and receipts.
- `paid` is the part a payment was found for: an automatic match or a confirmed payment in the invoice currency (`classeur/payments.py`). Nothing is
  found before a bank statement is read, so `statements` says whether one was: while it is false, show what was
  invoiced and say that paid cannot be told from unpaid yet, and list nobody as owing.
- `totals`: one entry per currency, the one you invoice most in first. Never one mixed sum.
- `months`: always twelve, oldest first (the example leaves eight out), in the first currency only. A month's `paid`
  is the paid part of what was invoiced that month, whenever the payment came.
- `waiting`: invoices with a positive remaining_amount after automatic and confirmed payments, oldest first, every currency, 500 at most. `number` is the
  invoice's own number or null; `counterparty` is the company or person's id (`/api/entities/{id}`) or null.
- `upcoming`: the six nearest dates the documents speak of, from today on (`current_facts`, as on a company's page).
  `title` is a short headline in sentence case and `description` is an optional supporting sentence with document
  context (null for legacy facts or when the title already says everything); `value` stays populated for older
  clients. `who` and `who_name` are the other side: the fact's subject, or its object when the subject is you. A
  `payment_due` whose invoice is paid is left out. `document_id` and `source` open the document at the sentence that
  says so (`/documents/5#e19`); both can be null.

## Companies & people

### `GET /api/entities?kind=`

Lists the team’s external contacts, latest record first. The directory includes an unclassified entry (`other`) only
when at least one record names it as the counterparty. The `kinds` filter uses the same rule. Entities mentioned only
in facts or links keep their detail pages. Tests are in `tests/test_entity_pages.py`.

```json
{
  "entities": [{"id": 2, "kind": "company", "name": "Lumen Studio SAS", "records": 1,
                "latest": "2026-11-20T00:00:00+00:00", "waiting": 0}],
  "kinds": ["company"],
  "kind": null
}
```

- `waiting`: how many invoices you sent them in the last 12 months with a remaining balance, the same ones
  `GET /api/overview` lists.

### `GET /api/entities/{id}?lang=`

Replaces `/entities/{id}`. Works for your own entries too (`entity.is_me`). Optional `lang` (`en` or `fr`) localizes
`upcoming` titles and descriptions (and applies stored or cached translations to `timeline`).

```json
{
  "entity": {"id": 2, "kind": "company", "name": "Lumen Studio SAS", "is_me": false,
             "identifiers": {"siren": "123456789"}, "aliases": []},
  "upcoming": [
    {"id": 1, "subject": 2, "predicate": "payment_due", "object": 1, "title": "Invoice F-2026-117 due",
     "description": "€1,234.56 payable to Lumen Studio SAS.", "value": "€1,234.56 payable to Lumen Studio SAS.",
     "happens_at": "2026-12-15T00:00:00+00:00", "stated_at": "2026-11-20T00:00:00+00:00", "source": 5,
     "subject_name": "Lumen Studio SAS", "object_name": "Atelier Exemple SARL", "document_id": 1}
  ],
  "timeline": [],
  "invoices": [
    {"id": 1, "type": "invoice", "occurred_at": "2026-11-20T00:00:00+00:00", "direction": "received",
     "counterparty": 2, "own_entity": 1, "amount_net": 1028.8, "amount_tax": 205.76, "amount_gross": 1234.56,
     "currency": "EUR",
     "fields": {"number": "F-2026-117", "parties": ["Lumen Studio SAS"], "summary": "An invoice."},
     "sources": [2, 3, 5], "confidence": null, "document_id": 1,
     "seen": "received", "other": "Atelier Exemple SARL", "paid_on": "2026-11-25T00:00:00+00:00"}
  ],
  "totals": {"received": [{"currency": "EUR", "total": 1234.56}], "sent": []},
  "payments": [
    {"id": 3, "occurred_at": "2026-11-25T00:00:00+00:00", "amount_gross": -1234.56, "currency": "EUR",
     "fields": {"label": "VIR SEPA LUMEN STUDIO"}, "document_id": 3, "invoice_doc": 1,
     "invoice_number": "F-2026-117"}
  ],
  "others": [],
  "linked": []
}
```

- `identifiers` here is an object (`siren`, `eik`, `vat` are strings; `iban`, `emails`, `phones`, `domains` are
  lists).
- `upcoming`: the latest dated facts still ahead, soonest first. `timeline`: every fact about it, newest first; the
  same fields. Link a fact to `document_id` at element `source` when they are not null.
- `invoices`: invoices, credit notes and receipts. `seen` is the direction from your side (null = unknown), `other`
  is your company on the other side (or, on one of your own entries' pages, the other party). For a fully matched
  invoice, `paid_on` gives the latest contributing payment date when available. Use `payment_status` to distinguish
  unmatched, partial, and fully matched invoices.
- `totals`: invoices and receipts summed per direction and per currency; never one mixed sum.
- `payments`: the bank lines that paid its invoices; `document_id` is the statement, `invoice_doc` the invoice.
- `others`: contracts, emails, calls and other records, the fields of a record plus `document_id`.
- `linked`: `[{"type", "id", "name", "kind"}]`, the entities it is linked to (`works_at`, `client_of`, …).

### Invoice and receipt payments

The document and company APIs expose `payment_status`, `paid_amount`, and `remaining_amount` for payable records.
`unmatched` means no matching payment evidence has been found. `partial` and `paid` reflect the amount supported
by statement lines, in the invoice currency.

- `GET /api/records/{invoice_id}/payments` returns `status`, `currency`, `paid_amount`, `remaining_amount`,
  and the supporting `payments`. Each entry identifies the source statement, the bank amount and currency, the
  amount credited in invoice currency, and whether the evidence is automatic or user-confirmed.
- `GET /api/records/{invoice_id}/payment-candidates?q=&offset=0` searches eligible bank lines and returns up to 20
  entries in `lines`, each with its available amount, plus `has_more`. Lines whose available amount is exactly the
  invoice's remaining balance, in the invoice currency, come first; the rest follow newest first.
- `POST /api/records/{invoice_id}/payments` accepts a `bank_line_id` and either an `amount` in the invoice currency
  or `"settle_balance": true` for whatever the invoice still lacks. For example, `{"bank_line_id": 37, "amount": "125.00"}`
  credits 125.00 toward the invoice. Any currency works the same way. For a transfer in another currency than the
  invoice's, the full bank line is allocated and no exchange rate is applied: the credit is the balance, or the
  `amount` the user supplies.
- `DELETE /api/records/{invoice_id}/payments/{confirmation_id}` removes a manual confirmation and recalculates
  the balance. Both write operations return the updated payment detail.

### `DELETE /api/entities/{id}`

Removes a company or person that is not one of the team's own. Its documents and records stay (the records lose
their counterparty); its facts and links go. The removal is written in the corrections ledger, so the entity is
removed again each time documents are read, and Undo brings it back. Tests: `tests/test_entity_removal.py`.

```json
{"status": "removed", "correction_id": 3, "entity": {"id": 3, "name": "Lumen Studio SAS", "kind": "company"}}
```

Undo with `POST /api/corrections/3/undo`. After an undo the entity is back under a **new id**: reload the list.

```
409 {"detail": "Atelier Exemple SARL is one of your own entries: remove it on Who I am instead."}
404 {"detail": "Entity 999 does not exist."}
```

## Chat

### `POST /api/chat`

Replaces `POST /chat`: the same stream, one JSON object per line (`application/x-ndjson`).
Tests: `tests/test_chat_page.py`.

```json
{"question": "Who still owes me money?", "history": [{"question": "…", "answer": "…"}]}
```

`question` is 1 to 4,000 characters. `history` is the earlier turns of this conversation. The server uses the last 10.
`model` is optional and defaults to `default_model`. An optional `conversation_id` UUID groups turns in demo
telemetry. With capture enabled, the response includes `X-Request-ID` and the accepted question, history, and
events are available to administrators. [Admin telemetry](demo-telemetry.md)

```
422 {"detail": "a question is 1 to 4,000 characters"}
```

The events, in order: any number of `step` and `proposal`, then exactly one `answer` or one `error`.

```json
{"type": "step", "tool": "search", "args": {"query": "facture Lumen"}, "summary": "10 hits", "seconds": 0.412,
 "failed": false}
{"type": "step", "tool": "open", "args": {"element_id": 12}, "summary": "11 elements around e12", "seconds": 0.02,
 "failed": false, "document": {"id": 4, "filename": "Quote.pdf"}}
{"type": "proposal", "proposal": {"id": 1, "kind": "correct_record", "status": "pending",
 "title": "Correct invoice on doc.pdf", "links": [{"label": "doc.pdf", "href": "/documents/1"}],
 "rows": [{"field": "currency", "before": "EUR", "after": "USD"}], "note": null, "counts": null}}
{"type": "answer", "text": "Lumen Studio still owes 1,234.56 EUR [e12].", "html": "…", "cut": false,
 "seconds": 8.3, "ending": "answered", "blank": false, "cited_elements": [12], "cited_documents": [],
 "element_documents": {"12": 4}, "document_names": {"4": "Quote.pdf"}}
{"type": "error", "text": "Something went wrong while answering. Please try again.", "ending": "error",
 "status": null, "seconds": 0.0}
```

- `step.tool` is `sql`, `search`, `open`, or a correction tool (`correct_record`, `state_fact`, `retract_fact`,
  `merge_entities`). For `open`, `document` names the file being read ("Reading Quote.pdf"); it is null if the
  element does not exist.
- `answer.text` is plain text with citations written `[e12]`, `[d4]` or `[e12, e13]`. Only the ids listed in
  `cited_elements` and `cited_documents` are real: make those into links, and leave any other bracket as text.
  `element_documents` gives each cited element's document, so `[e12]` opens `/documents/4` at element 12
  (`/documents/4#e12` in the app). `document_names` gives the file name of every document the answer cites, by
  element or directly, for the source cards under it; a guest gets it too. An id of another team's has no entry in
  either. **Do not use `html`**: it is the old page's rendering, with the old page's links.
- `answer.cut: true`: the model ran out of time or tool calls and answered from what it had.
- `proposal` is a correction waiting for the person: show its `title`, its `rows` (`field`, `before`, `after`), its
  `note` when not null, and Apply and Dismiss (below). `links[].href` are app paths, `/documents/{id}` and
  `/entities/{id}`.
- A guest's `step` has no `result`, a guest's `answer` and `error` have no `tokens` and no `cost`, and a guest's
  `error.text` is always the sentence above. An admin gets the raw ones.
- A cross-site request is refused with 403 before the stream starts.

## Corrections

Tests: `tests/test_correction_routes.py`, `tests/test_two_teams.py`.

### `GET /api/corrections`

Replaces `/corrections`: what the team corrected, newest first, and the corrections that no longer fit.

```json
{
  "conflicts": [],
  "entries": [
    {"id": 3, "kind": "remove_entity", "summary": "Remove Lumen Studio SAS",
     "evidence": "Removed on Companies & people", "status": "active",
     "created_at": "2026-11-25T06:04:13.711656+00:00", "revoked_at": null,
     "conflict_code": null, "conflict_message": null},
    {"id": 1, "kind": "correct_record", "summary": "Record (doc:e05df68f4f049105:main): currency=USD",
     "evidence": "That invoice was in dollars", "status": "revoked",
     "created_at": "2026-11-25T06:04:13.661047+00:00", "revoked_at": "2026-11-25T06:04:13.694749+00:00",
     "conflict_code": null, "conflict_message": null}
  ]
}
```

- `status`: `active`, `revoked` (undone) or `conflict`. Offer Undo on every entry that is not `revoked`.
- `evidence` is the chat message that asked for the correction.
- `conflicts` repeats the entries whose `status` is `conflict`:
  `{"correction_id", "kind", "summary", "code", "message", "recorded_at"}`. `code` is `prior_mismatch`,
  `target_missing` or `target_ambiguous`.

### `POST /api/corrections/proposals/{id}/apply`

No body. Applies a proposal from the chat. Calling it again is harmless.

```json
{"status": "applied", "proposal_id": 1, "correction_id": 1, "already_applied": false}
```

Keep `correction_id` for the card's Undo. 409 when the row changed since the proposal was made, or the proposal was
dismissed; 404 for an unknown proposal or another team's.

### `POST /api/corrections/proposals/{id}/dismiss`

```json
{"status": "dismissed", "proposal_id": 2, "already_dismissed": false}
```

```
409 {"detail": "This proposal was already applied; use Undo on the correction instead."}
```

### `POST /api/corrections/{id}/undo`

No body. Undoes a correction (or an entity's removal) and re-reads the team's documents without it. Calling it
again is harmless.

```json
{"status": "revoked", "correction_id": 1, "revoke_id": 2, "already_revoked": false, "conflicts": 0}
```

```
404 {"detail": "Correction 999 does not exist."}
```

## AI apps (MCP)

papertight is a remote MCP server for AI assistants (Claude, ChatGPT, Le Chat, Cursor, Claude Code). **All of this is
off unless `MCP_ENABLED=on`**, and when `MCP_TEAMS` lists team ids only those teams can connect. Off, the
`/.well-known/oauth-*` documents, `/oauth/*` and `/mcp` answer 404, the `/api/oauth/*` routes answer 404 (after the
sign-in check), and `GET /api/session` has no `mcp_url`. Code: `classeur/oauth.py`, `classeur/mcp_server.py`,
`classeur/mcp_tools.py`.

Everything is read-only today. The scopes are `mcp:read` (always granted) and `mcp:write` (an app may ask and the
person may tick it, but no tool uses it yet).

### Discovery

- `GET /.well-known/oauth-protected-resource` (also at `/.well-known/oauth-protected-resource/mcp`):

  ```json
  {"resource": "https://docs.example.com/mcp", "authorization_servers": ["https://docs.example.com"],
   "scopes_supported": ["mcp:read", "mcp:write"], "bearer_methods_supported": ["header"]}
  ```

- `GET /.well-known/oauth-authorization-server`:

  ```json
  {"issuer": "https://docs.example.com", "authorization_endpoint": "https://docs.example.com/oauth/authorize",
   "token_endpoint": "https://docs.example.com/oauth/token", "revocation_endpoint": "https://docs.example.com/oauth/revoke",
   "registration_endpoint": "https://docs.example.com/oauth/register", "response_types_supported": ["code"],
   "grant_types_supported": ["authorization_code", "refresh_token"], "code_challenge_methods_supported": ["S256"],
   "token_endpoint_auth_methods_supported": ["none"], "scopes_supported": ["mcp:read", "mcp:write"],
   "client_id_metadata_document_supported": true}
  ```

Public clients only (no client secret), PKCE S256 required. An app identifies itself with a client id metadata
document (its `client_id` is an https URL) or registers with `POST /oauth/register`. Both discovery routes and the
token routes answer CORS preflight (`OPTIONS`).

### OAuth endpoints

OAuth errors are `{"error": "<code>", "error_description": "<one sentence>"}`, not the app's `{"detail": ...}`.

- `POST /oauth/register`: dynamic client registration (RFC 7591), JSON body with `redirect_uris` (1 or more; https to
  a public host, `http://127.0.0.1` or `http://localhost` unless `MCP_ALLOW_LOCALHOST_REDIRECT=off`, or an app's own
  scheme), optional `client_name`, and `token_endpoint_auth_method` that must be `"none"` if given. **201**:

  ```json
  {"client_id": "<token>", "client_id_issued_at": 1764412345, "client_name": "Claude", "redirect_uris": ["https://claude.ai/api/mcp/auth_callback"],
   "token_endpoint_auth_method": "none", "grant_types": ["authorization_code", "refresh_token"], "response_types": ["code"]}
  ```

  400 `invalid_client_metadata` or `invalid_redirect_uri`; 429 `too_many_requests` (20 registrations per address per
  hour). A client that never gets a grant is forgotten after 7 days.
- `GET /oauth/authorize`: where the app sends the browser (`response_type=code`, `client_id`, `redirect_uri`,
  `code_challenge` with `code_challenge_method=S256`, optional `state`, `scope`, `resource`). The request is checked
  and kept, then the browser is redirected (303) to `/oauth/authorize?req=<id>` alone. Signed out, that goes to
  `/sign-in` and, after sign-in, back to the consent screen; signed in, it is the consent screen (the React app,
  `noindex`). Any bad request (an unknown app, an unregistered `redirect_uri`, a bad `response_type`, scope or
  challenge) is a plain-text 400 and never a redirect: the browser goes to the app's `redirect_uri` only after the
  person approves or denies. More than 30 requests per address in 10 minutes is a plain-text 429 (an IPv6 address
  counts by its /64, here and for registrations).
- `POST /oauth/token` (form body): `grant_type=authorization_code` with `code`, `redirect_uri`, `client_id` and
  `code_verifier`, or `grant_type=refresh_token` with `refresh_token` and `client_id`. 200:

  ```json
  {"access_token": "<token>", "token_type": "Bearer", "expires_in": 3600, "refresh_token": "<token>", "scope": "mcp:read"}
  ```

  The access token lasts 1 hour, the refresh token 30 days and is rotated at every use; a refresh token used twice
  revokes the whole grant. A code lasts 60 seconds and works once. 400 `invalid_request`, `invalid_grant`,
  `invalid_client` or `unsupported_grant_type`. The scopes are the grant's current ones.
- `POST /oauth/revoke` (form body `token`): revokes the grant behind an access or refresh token. 200 with an empty
  body, also for a token it does not know (RFC 7009); 400 `invalid_request` without `token`.

### Consent and connected apps (`/api/oauth/*`)

These need a session (**401** otherwise) and answer 404 while MCP is off. Tests: `tests/test_oauth_routes.py`.

#### `GET /api/oauth/requests/{req}`

The consent screen's card for a live authorization request (10 minutes). 404 `{"detail": "This authorization request
has expired. Start again from your AI app."}` when it is unknown, ended or already answered.

```json
{"client_name": "Claude", "client_host": "claude.ai", "email": "camille@example.com", "write_offered": false, "refused": null}
```

`refused` is `null`, `"team"` (the team is not in `MCP_TEAMS`) or `"apps"` (the plan's number of connected apps is
reached). `write_offered` is whether the app asked for `mcp:write`.

#### `POST /api/oauth/requests/{req}/approve`

Body `{"write": false}` (`true` only counts when the app asked for write). Answers `{"redirect": "<the app's
redirect_uri with code and state>"}`; send the browser there. 403 `{"detail": "..."}` when `refused` is not `null`;
404 when the request ended.

#### `POST /api/oauth/requests/{req}/deny`

No body. Answers `{"redirect": "<the app's redirect_uri with error=access_denied and state>"}`. 404 when the request
ended.

#### `GET /api/oauth/grants`

The team's live connections, oldest first.

```json
{"grants": [{"id": 3, "client_name": "Claude", "client_host": "claude.ai", "scopes": ["mcp:read"],
             "created_at": "2026-11-29T09:12:00+00:00", "last_used_at": "2026-11-29T09:40:00+00:00"}]}
```

`last_used_at` is `null` until the app calls `/mcp`.

#### `PATCH /api/oauth/grants/{id}`

Body `{"write": false}` drops `mcp:write` from the grant at once and answers the grant as above. `{"write": true}` on
a grant without write is **409** `{"detail": "Write access needs a new authorization from the app."}`. 404 for an
unknown, revoked or other team's grant.

#### `DELETE /api/oauth/grants/{id}`

Revokes the grant and every token of it. `{"status": "revoked"}`; 404 for an unknown, revoked or other team's grant.

### `/mcp`

The MCP endpoint (Streamable HTTP, stateless, JSON responses). **POST only**, with `Authorization: Bearer
<access token>`. Tests: `tests/test_mcp.py`, `tests/test_mcp_metering.py`.

| Answer | When |
|---|---|
| 404 `Not Found` | MCP is off |
| 405 `Method Not Allowed` (`Allow: POST`) | any other method (GET, DELETE): there is no stream and no session |
| 403 `Cross-site request refused` | an `Origin` that is not the address the request came to or one of `PUBLIC_HOSTS` |
| 401 `A valid access token is required.` | no token, or one that is unknown, expired, revoked or for another resource; `WWW-Authenticate: Bearer resource_metadata="<base>/.well-known/oauth-protected-resource"` |
| 403 `This workspace cannot connect AI apps.` | the grant lacks `mcp:read` or the team is not in `MCP_TEAMS` |

Refusals are plain text. A tool that cannot answer returns a normal MCP result with `isError: true` and one
sentence (a rate limit, a missing document, the Free allowance used up), never a stack trace. Tools never return a
document's raw `error`, its `parsed` output, `progress`, costs or tokens, even for an admin. They take no `lang` (no
tool calls a model); the assistant translates. Output is capped at 200 rows per list and 12,000 characters of text;
a cut list shows in `truncated` with its full length (`{"invoices": 523}`).
Every document, passage and company carries its `url` into the app (`/documents/{id}`, `/documents/{id}#e{element}`,
`/entities/{id}`). Every tool is annotated read-only.

#### Tools

| Tool | Inputs | Output |
|---|---|---|
| `get_workspace_overview` | none | `who_i_am` (your own companies), invoices sent in the last 12 months and how much was paid (per currency and per month), the ones `waiting`, `upcoming` dates, `statements` (whether any bank statement is known), and `documents` (`total`, `read`, `processing`) |
| `browse_documents` | `q` (words), `folder`, `year`, `month`, `cursor`, `limit` (1 to 200, default 50) | `documents` newest first, each with status, stage, amount and `url`; `next_cursor`; a match on `q` shows its passage |
| `get_document` | `document_id`, `elements_offset` (0), `elements_limit` (1 to 100, default 50) | the document, its parent and attached files, its `records` (each invoice with `payment_status` and `payment_detail`; bank statement lines with the invoices they pay), and `elements` a page at a time with `elements_total` |
| `search_passages` | `query`, `document_ids` (optional), `k` (1 to 25, default 10; at most 5 on Free) | `text` with one line per hit (`[e<element id>] d<document id>`, file, page or sheet, snippet) and `links` from each `e<id>` to its place in papertight |
| `open_passage` | `element_id`, `around` (0 to 20, default 5) | `text` with the passage (marked `>`) and its neighbours in the same document, and `links` |
| `list_entities` | `q` (name), `kind`, `offset` (0), `limit` (1 to 200, default 50) | `entities` latest first with record counts, latest date and invoices still waiting; `kinds`; `total` (how many match) and `next_offset` (`null` on the last page) |
| `get_entity` | `entity_id` | one company or person: identifiers and aliases, invoices, receipts and credit notes with payment status, totals per currency, matched payments, contracts and other records, next dates, timeline, linked companies |
| `run_sql` | `query` (one read-only DuckDB statement: select, with, values, table or from) | `text`: a header line, up to 200 rows, then the row count |

`run_sql` runs in an isolated, offline sandbox over a copy of the team's data, with a wall-clock timeout and a memory
cap per plan. Tables: `documents`, `entities`, `records`, `facts`, `links`, `current_facts`, `invoice_payments`
(one row per invoice with its `payment_status`) and `payment_evidence` (the bank lines that pay each invoice); the
exact columns, how the tables join, the usual JSON keys and example queries (each one run by
`tests/test_sql_sandbox.py`) are in the tool's description. When the sandbox is not configured
(`SQL_SANDBOX_URL` unset) or the statement fails or exceeds its budget, the result is an error whose text starts with `error:`.

#### Plans and limits

Limits are per team, in sliding 60-second windows (refused attempts count). With `BILLING_ENABLED=off` the Pro limits
apply and connected apps are unlimited.

| | Free | Essential | Pro |
|---|---|---|---|
| Tool calls per 60 s | 12 | 60 | 120 |
| `search_passages` per 60 s | 4 | 20 | 40 |
| `run_sql` per 60 s | 12 | 20 | 40 |
| Calls at once (a call waits up to 10 s) | 1 | 3 | 5 |
| `run_sql` timeout, memory | 2 s, 32 MB | 3 s, 64 MB | 3 s, 64 MB |
| `run_sql` rows per table copied | 10,000 | 100,000 | 100,000 |
| `search_passages` `k` at most | 5 | 25 | 25 |
| Connected apps | 1 | 5 | 10 |

**Metering.** Protocol methods (`initialize`, `tools/list`, `ping`) are free. A tool call on **Free** opens a 60-second
window, one row in `questions` with `source='mcp'`, and calls inside the window share it; each window counts as one of
the 30 monthly questions, together with web chat questions. When the 30 are used and no window is open, the tool
returns an error result with the reset date and the `/me` address. On **Essential and Pro** MCP is unlimited, never
counted against the 300 or 1,500 web chat questions, and web chat never blocks MCP.

## Not JSON

- `GET /gpu`, `GET /gpu/stream`: the owner's GPU pages, unchanged, for an admin only. Anyone else, signed in or not,
  gets 404.
- Every other GET: when `web/dist/index.html` exists, the file under `web/dist` at that path, or `index.html` (sent
  with `Cache-Control: no-cache`) for any path that is not a file, so the app's own router handles `/documents/3`,
  `/invite/<token>` and the rest. `index.html` carries the tags a chat app reads to show a card for a shared link
  (title, description, the picture `og.jpg`); under `/invite/` the card's title is "You’re invited to papertight".
  Paths under `/api` and `/gpu` are never answered with `index.html`: an unknown
  one is a 404. When the app is not built, every such GET answers 503 with the plain text
  ``papertight's web app is not built yet: run `npm run build` in web/.``. `WEB_DIST` names another folder.
