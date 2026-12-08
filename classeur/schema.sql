-- Run the deferred team-version triggers now (and for the rest of this transaction): pending events would block later
-- DDL on the same tables. On the superuser connection with no team set the bump is a no-op.
set constraints all immediate;
create extension if not exists vector;
create extension if not exists pg_trgm;
create extension if not exists btree_gin;

-- The app's and the workers' login, made first: grants further down name it, and a fresh server has no such role.
-- Roles are shared by every database on the server, so the app and the tests may both get here at once. Its password
-- is set by db.apply_schema.
do $$ begin
  create role classeur_app login nosuperuser noinherit nocreatedb nocreaterole nobypassrls;
exception when duplicate_object then null; end $$;

-- Every file, and every file inside a file (email attachment, message in an .mbox).
create table if not exists documents (
  id               bigserial primary key,
  parent_id        bigint references documents on delete cascade,
  sha256           text not null unique,
  filename         text not null,
  mime             text,
  kind             text,                        -- pdf, image, docx, xlsx, csv, email, json, … (free text)
  method           text,                        -- factur-x, docling, openpyxl, email, json, ocr:paddleocr-vl, ocr:olmocr
  parsed           jsonb,                       -- raw reader/engine output, kept for debugging and re-runs
  status           text not null default 'queued',  -- queued, parsing, ocr, extracting, done, failed, unsupported
  error            text,
  created_at       timestamptz not null default now()
);

-- Every piece of text with its exact source. What search finds and what answers cite.
create table if not exists elements (
  id          bigserial primary key,
  document_id bigint not null references documents on delete cascade,
  kind        text not null,                    -- title, paragraph, table, row, email_body, item, … (free text)
  text        text not null,
  page        int,
  bbox        real[],                           -- [x0, y0, x1, y1] as fractions (0–1) of page width/height, top-left origin, when the reader gives one
  locator     jsonb,                            -- {"sheet":"Q3","row":12} · {"path":"$.transcript[41]"}
  confidence  real,
  method      text,                             -- how this element was read; a mixed PDF has docling and ocr elements
  embedding   vector(1024),
  tsv         tsvector generated always as (to_tsvector('simple', text)) stored
);

-- Work queue. Workers take jobs with SELECT … FOR UPDATE SKIP LOCKED.
create table if not exists jobs (
  id          bigserial primary key,
  document_id bigint not null references documents on delete cascade,
  stage       text not null,                    -- parse, ocr, extract, resolve, embed
  status      text not null default 'queued',   -- queued, running, done, failed
  worker      text,                             -- cpu, ocr:<engine>@<host>
  attempts    int not null default 0,
  error       text,
  updated_at  timestamptz not null default now()
);

-- GPU benchmark: one row per batch.
-- pages/min = pages / seconds × 60 · $/1,000 pages = price_per_hr / (pages / seconds × 3600) × 1000
create table if not exists ocr_runs (
  id            bigserial primary key,
  engine        text not null,                  -- olmocr, paddleocr-vl, lightonocr-3-4b, lightonocr-3-0.8b
  gpu           text,                           -- e.g. RTX-4090
  provider      text,                           -- vast, runpod
  price_per_hr  numeric(8,4),                   -- live openGPU price at run time
  pages         int not null,
  seconds       real not null,                  -- processing time, model already loaded
  cold_start_s  real,                           -- boot + model load
  vram_gb       real,
  accuracy      jsonb,                          -- {"number": 0.98, "total": 0.96, …} on the checked set
  ran_at        timestamptz not null default now()
);

-- Postgres doesn't index foreign keys on its own; the document pages look elements and children up by these.
create index if not exists elements_document_id on elements (document_id);
-- embed_skip: a spreadsheet row with no words (only numbers and formulas) gets no vector; full text and SQL find it.
-- Rows used to be embedded whole and are embedded by their words now (search.embed_text): their old vectors go once.
do $$ begin
  if not exists (select 1 from information_schema.columns
                 where table_schema = 'public' and table_name = 'elements' and column_name = 'embed_skip') then
    alter table elements add column embed_skip boolean not null default false;
    update elements set embedding = null where kind = 'row' and embedding is not null;
  end if;
end $$;
-- md5 of the text the vector was made from (search.embed_text): a team's identical texts share one vector.
alter table elements add column if not exists embed_key text;
-- The embed worker looks for elements without a vector every second.
drop index if exists elements_unembedded;
create index if not exists elements_to_embed on elements (id) where embedding is null and not embed_skip and btrim(text) <> '';
-- embed_waiting() counts only passages: rows wait in the hundreds of thousands, passages rarely in more than thousands.
create index if not exists elements_to_embed_passages on elements (id)
  where embedding is null and not embed_skip and btrim(text) <> '' and kind <> 'row';
create index if not exists documents_parent_id on documents (parent_id);

-- Memory A (phase 3). The model's answer is kept, so resolution re-runs from it for free.
alter table documents add column if not exists extraction jsonb;
-- The rented GPU's page count while it reads a document: {"done": 37, "total": 112}. Null otherwise.
alter table documents add column if not exists progress jsonb;
-- When the document was let through to be read: the 30-day period it counts in (classeur/usage.py). Null for what was there
-- before plans were capped, for files found inside other files, and while it is held over the month's cap.
alter table documents add column if not exists counted_at timestamptz;

-- Companies and people, including you (is_me). The "who I am" page edits the is_me rows.
create table if not exists entities (
  id          bigserial primary key,
  kind        text not null,                    -- company, person, … (free text)
  name        text not null,
  is_me       boolean not null default false,
  identifiers jsonb not null default '{}',      -- {"siren":…, "eik":…, "vat":…, "iban":[…], "domains":[…], "emails":[…], "phones":[…]}
  aliases     text[] not null default '{}',
  attributes  jsonb not null default '{}'       -- anything else learned: role, address, …
);

-- What a document is, as read by the AI. Strict columns only where sums, sorting and filters need them.
create table if not exists records (
  id           bigserial primary key,
  document_id  bigint not null references documents on delete cascade,
  type         text not null,                   -- invoice, quote, contract, bank_line, email, call, … (free text)
  occurred_at  timestamptz,                     -- invoice date, call time, email date, bank date
  counterparty bigint references entities on delete set null,  -- rebuilding the entities never deletes a record
  direction    text check (direction in ('sent', 'received')),
  amount_net   numeric(14,2),
  amount_tax   numeric(14,2),
  amount_gross numeric(14,2),
  currency     char(3),
  fields       jsonb not null default '{}',      -- everything else, any shape
  sources      bigint[] not null default '{}',   -- element ids
  confidence   real
);

-- Memory A. Dated things worth remembering. Append-only: a newer statement never overwrites an older one.
create table if not exists facts (
  id          bigserial primary key,
  subject     bigint not null references entities on delete cascade,
  predicate   text not null,                    -- callback, contract_ends, notice_deadline, payment_due, … (free text)
  object      bigint references entities on delete cascade,
  value       text,                             -- the fact in plain words
  happens_at  timestamptz,                      -- the date it's about
  stated_at   timestamptz,                      -- when it was said (the document's date)
  record_id   bigint references records on delete cascade,
  source      bigint references elements on delete cascade,
  confidence  real
);
-- Short headline for Coming up lists; value holds the concise description (or legacy plain text when title is null).
alter table facts add column if not exists title text;
-- Optional extraction-time translations, e.g. {"fr": {"title": "...", "description": "..."}}.
alter table facts add column if not exists translations jsonb;
alter table facts add column if not exists stable_key text;

-- Memory A. How things connect. Each side is an entity or a record.
create table if not exists links (
  id          bigserial primary key,
  type        text not null,                    -- works_at, client_of, supplier_of, paid_by, participant, mentions, replies_to, … (free text)
  from_entity bigint references entities on delete cascade,
  from_record bigint references records on delete cascade,
  to_entity   bigint references entities on delete cascade,
  to_record   bigint references records on delete cascade,
  record_id   bigint references records on delete cascade,  -- the record whose document stated it: re-reading replaces it
  source      bigint references elements on delete cascade,
  confidence  real,
  check (num_nonnulls(from_entity, from_record) = 1 and num_nonnulls(to_entity, to_record) = 1)
);

-- What's current: the latest statement per (subject, predicate, object). Used by the company/person pages.
-- ponytail: two parallel callbacks to the same person show as one here; the agent reads the full timeline.
-- security_invoker: the row rule on facts applies to whoever reads the view, not to the view's owner.
create or replace view current_facts with (security_invoker = true) as
  select distinct on (subject, predicate, object)
    id, subject, predicate, object, value, happens_at, stated_at, record_id, source, confidence, title, translations,
    stable_key
  from facts
  order by subject, predicate, object, stated_at desc nulls last, id desc;

create index if not exists entities_identifiers on entities using gin (identifiers);
create index if not exists records_type_occurred on records (type, occurred_at);
create index if not exists records_document on records (document_id);
create index if not exists records_counterparty on records (counterparty);
create index if not exists facts_subject_stated on facts (subject, stated_at);
create index if not exists links_record on links (record_id);

-- Several of you (a holding, its companies, yourself): which one of you each record belongs to.
alter table records add column if not exists own_entity bigint references entities on delete set null;
create index if not exists records_own_entity on records (own_entity);

-- Memory B (Graphiti, phases 4-6) was removed after phase 6: its column, its agent's views and its login go.
-- The login stays while another database (a phase 6 copy) still grants it something, and goes once that copy does.
alter table documents drop column if exists graphiti_episode;
alter table documents drop column if exists graphiti;
drop schema if exists agent_b cascade;
do $$ begin
  if exists (select from pg_roles where rolname = 'agent_b') then
    drop owned by agent_b;
    drop role agent_b;
  end if;
exception when dependent_objects_still_exist or undefined_object then null; end $$;

-- What any login could otherwise call or create: large objects, sleeping, advisory locks, temporary tables.
do $$ declare f regprocedure; begin
  for f in select p.oid::regprocedure from pg_proc p join pg_namespace n on n.oid = p.pronamespace
           where n.nspname = 'pg_catalog'
             and (p.proname like 'lo\_%' or p.proname like 'pg\_%advisory%'
                  or p.proname in ('loread', 'lowrite', 'pg_sleep', 'pg_sleep_for', 'pg_sleep_until'))
  loop execute format('revoke execute on function %s from public', f); end loop;
  execute format('revoke temporary on database %I from public', current_database());
end $$;

-- Chat corrections for Memory A (phase 5c): stable keys on derived rows, an append-only ledger, pending proposals,
-- and visible replay conflicts. None of these columns or tables are exposed to agent_a.
alter table records add column if not exists stable_key text;
alter table facts   add column if not exists stable_key text;
create index if not exists records_stable_key on records (stable_key) where stable_key is not null;
create index if not exists facts_stable_key   on facts   (stable_key) where stable_key is not null;

-- Original documents survive a re-read. Derived record ids do not.
create table if not exists payment_confirmations (
  id bigserial primary key,
  invoice_document bigint not null references documents on delete cascade,
  bank_document bigint not null references documents on delete cascade,
  bank_key text not null,
  invoice_direction text not null check (invoice_direction in ('sent', 'received')),
  invoice_amount numeric(14,2) not null check (invoice_amount > 0),
  invoice_currency char(3) not null,
  bank_allocated numeric(14,2) not null check (bank_allocated > 0),
  bank_amount numeric(14,2) not null check (abs(bank_amount) >= bank_allocated),
  bank_currency char(3) not null,
  bank_date timestamptz,
  bank_label text,
  unique (invoice_document, bank_document, bank_key)
);
create index if not exists payment_confirmations_bank on payment_confirmations (bank_document, bank_key);

create table if not exists corrections (
  id          bigserial primary key,
  kind        text not null check (kind in ('correct_record', 'state_fact', 'retract_fact', 'merge_entities', 'remove_entity', 'confirm_payment', 'revoke')),
  target_key  text,
  replaces_id bigint references corrections (id),
  payload     jsonb not null default '{}',
  prior       jsonb not null default '{}',
  evidence    text not null default '',
  created_at  timestamptz not null default now(),
  check ((kind = 'revoke') = (replaces_id is not null))
);
create unique index if not exists corrections_revoke_once on corrections (replaces_id) where kind = 'revoke';

create table if not exists correction_proposals (
  id            bigserial primary key,
  kind          text not null check (kind in ('correct_record', 'state_fact', 'retract_fact', 'merge_entities', 'confirm_payment')),
  target_key    text,
  payload       jsonb not null default '{}',
  prior         jsonb not null default '{}',
  card          jsonb not null default '{}',
  evidence      text not null default '',
  status        text not null default 'pending' check (status in ('pending', 'applied', 'dismissed')),
  correction_id bigint references corrections (id),
  created_at    timestamptz not null default now(),
  resolved_at   timestamptz
);

create table if not exists correction_conflicts (
  correction_id bigint primary key references corrections (id) on delete cascade,
  code          text not null,
  message       text not null,
  recorded_at   timestamptz not null default now()
);

-- Cached LLM translations for document summaries and facts, keyed by source content hash inside each team.
-- Stored separately from records and facts so resolve_all() never loses cached translations.
create table if not exists translations (
  id          bigserial primary key,
  lang        text not null,
  source_hash text not null,
  translated  jsonb not null,
  created_at  timestamptz not null default now()
);

-- Phase 6: one row per answer of an evaluation run. It lives in classeur_eval and stays empty elsewhere; neither
-- agent login can read it.
create table if not exists eval_runs (
  id                bigserial primary key,
  run               text not null,
  pass              int not null,
  question_id       int not null,
  memory            text not null check (memory in ('a', 'b')),
  model             text not null,
  commit            text not null,
  key_sha256        text not null,
  settings          jsonb not null default '{}',   -- model id, provider, reasoning, today
  answer            text,                          -- null when the turn gave no text
  ending            text not null check (ending in ('answered', 'forced', 'truncated', 'timeout', 'transport', 'error')),
  error             text,
  attempts          int not null default 1,
  steps             jsonb not null default '[]',   -- [{tool, args, result, seconds, failed}]
  cited_elements    bigint[] not null default '{}',
  cited_documents   bigint[] not null default '{}',
  tokens_prompt     int not null default 0,
  tokens_completion int not null default 0,
  cost              numeric,
  cost_estimated    boolean not null default false,
  seconds           real,
  citation          text check (citation in ('exact', 'document', 'none')),
  ungrounded        int,
  mark_token        text unique,
  correct           boolean,
  contradicts       boolean,
  mark_reason       text,
  marked_at         timestamptz,
  created_at        timestamptz not null default now(),
  unique (run, pass, question_id, memory, model)
);

-- Teams (the demo). Every row of the ten tables below belongs to a team, and the database itself keeps teams apart:
-- the app and the workers sign in as classeur_app, which is no superuser, so the row rule on each table shows, takes
-- and changes only the rows of the team set on the connection (db.connect(team=…)). No team set: no row at all.
create table if not exists teams (
  id         bigserial primary key,
  name       text not null,
  created_at timestamptz not null default now()
);
alter table teams add column if not exists plan_override text
  check (plan_override in ('free', 'essential', 'pro'));
alter table teams add column if not exists plan_override_until timestamptz;
-- Goes up by one whenever the team's structured data changes (triggers below), so the SQL sandbox knows when its
-- snapshot of the team is stale.
alter table teams add column if not exists data_version bigint not null default 0;

-- Polar subscription state per team (classeur/billing.py). Read by classeur_app for session and mail-in gating;
-- written only as the superuser from webhooks, sync, and account deletion. Never exposed to agent_a.
create table if not exists team_billing (
  team_id               bigint primary key references teams on delete cascade,
  polar_customer_id     text unique,
  polar_subscription_id text unique,
  polar_product_id      text,
  plan                  text not null default 'free' check (plan in ('free', 'essential', 'pro')),
  interval              text check (interval in ('month', 'year')),
  status                text not null default 'none'
                        check (status in ('none', 'incomplete', 'incomplete_expired', 'trialing', 'active',
                                          'past_due', 'canceled', 'revoked', 'unpaid', 'paused', 'trial_ended')),
  cancel_at_period_end  boolean not null default false,
  current_period_end    timestamptz,
  last_event_at         timestamptz,
  updated_at            timestamptz not null default now()
);

-- When the live subscription started (Polar's started_at): a subscriber's allowance periods count from it
-- (classeur/usage.py). Null without a live subscription.
alter table team_billing add column if not exists started_at timestamptz;

-- Polar webhook idempotency and non-PII audit log (written as the superuser only).
create table if not exists billing_webhook_events (
  webhook_id            text primary key,
  event_type            text not null,
  team_id               bigint references teams on delete set null,
  polar_customer_id     text,
  polar_subscription_id text,
  event_timestamp       timestamptz not null,
  received_at           timestamptz not null default now(),
  summary               jsonb not null default '{}'
);
create index if not exists billing_webhook_events_team on billing_webhook_events (team_id);

-- One row per question asked in the chat, for the month's cap (classeur/usage.py).
create table if not exists questions (
  id       bigserial primary key,
  asked_at timestamptz not null default now()
);
-- MCP calls are metered in 60-second windows: one row per window, source 'mcp', window_ends_at when it closes.
alter table questions add column if not exists source text not null default 'chat' check (source in ('chat', 'mcp'));
alter table questions add column if not exists window_ends_at timestamptz;

-- Who may sign in. One invite makes one team with one person, for now. No row rules on these four tables: sign-in
-- runs before any team is known. Only the server's own code reads them; the chat model's logins get nothing on them.
create table if not exists users (
  id               bigserial primary key,
  team_id          bigint not null references teams on delete cascade,
  name             text not null,
  email            text not null unique check (email = lower(email)),  -- the sign-in name, and where access and reset links are sent
  password_hash    text,                        -- null until the invite is used
  is_admin         boolean not null default false,
  failed_logins    int not null default 0,
  locked_until     timestamptz,
  first_visit_done boolean not null default false,
  created_at       timestamptz not null default now()
);
create table if not exists invites (
  token_hash text primary key,                  -- SHA-256 of the token in the link
  user_id    bigint not null references users on delete cascade,
  expires_at timestamptz not null default now() + interval '14 days',
  used_at    timestamptz
);
create table if not exists sessions (
  token_hash text primary key,                  -- SHA-256 of the cookie
  user_id    bigint not null references users on delete cascade,
  expires_at timestamptz not null default now() + interval '30 days'
);
-- MCP sign-in (OAuth 2.1). No row rules, like sessions: tokens are checked and clients register before any team is
-- known. Every secret is stored as its hash. Routes that list grants filter on team_id themselves.
create table if not exists oauth_clients (
  client_id    text primary key,
  kind         text check (kind in ('cimd', 'dcr')),
  name         text not null,
  host         text not null,
  redirect_uris text[] not null,
  metadata     jsonb not null default '{}',
  fetched_at   timestamptz,
  expires_at   timestamptz,
  created_at   timestamptz not null default now()
);
create table if not exists oauth_pending_requests (
  id             text primary key,
  client_id      text not null references oauth_clients on delete cascade,
  redirect_uri   text not null,
  state          text,
  scope_requested text[] not null,
  code_challenge text not null,
  resource       text not null,
  expires_at     timestamptz not null,
  created_at     timestamptz not null default now()
);
create table if not exists oauth_grants (
  id           bigserial primary key,
  user_id      bigint not null references users on delete cascade,
  team_id      bigint not null references teams on delete cascade,
  client_id    text not null references oauth_clients on delete cascade,
  client_name  text not null,
  client_host  text not null,
  scopes       text[] not null,
  created_at   timestamptz not null default now(),
  last_used_at timestamptz,
  revoked_at   timestamptz
);
create table if not exists oauth_auth_codes (
  code_hash      text primary key,
  grant_id       bigint not null references oauth_grants on delete cascade,
  redirect_uri   text not null,
  code_challenge text not null,
  resource       text not null,
  scopes         text[] not null,
  expires_at     timestamptz not null,
  used_at        timestamptz
);
create table if not exists oauth_tokens (
  token_hash  text primary key,
  kind        text not null check (kind in ('access', 'refresh')),
  grant_id    bigint not null references oauth_grants on delete cascade,
  family_id   text not null,
  resource    text not null,
  scopes      text[] not null,
  expires_at  timestamptz not null,
  replaced_at timestamptz,
  revoked_at  timestamptz,
  created_at  timestamptz not null default now()
);
create index if not exists oauth_grants_team on oauth_grants (team_id);
create index if not exists oauth_tokens_grant on oauth_tokens (grant_id);
create index if not exists oauth_auth_codes_grant on oauth_auth_codes (grant_id);
-- The Mac app's browser sign-in (classeur/app_sign_in.py): one row per flow, found by the hash of the browser's
-- app_sign_in cookie while the person signs in and chooses (10 minutes), then by the hash of the one-use code the app
-- trades for a session (60 seconds). A row goes when used, cancelled or ended (swept at each new flow). No team and no
-- row rule, like sessions: the app's login finds a row only by a hash of a secret it was given.
create table if not exists app_sign_ins (
  flow_hash  text primary key,
  challenge  text not null,                                 -- the app's S256 code challenge (RFC 7636)
  state      text not null,                                 -- the app's state, given back as it came
  csrf       text not null,                                 -- the consent form's own token
  expires_at timestamptz not null,
  user_id    bigint references users on delete cascade,     -- who approved, once they have
  code_hash  text unique
);
-- The landing page's waiting list: addresses left by people who asked for an invite. No row rules either: there is
-- no team yet. The app only adds to it; the addresses are read on the owner's admin page, as the superuser.
create table if not exists waitlist (
  email      text primary key check (email = lower(email)),
  created_at timestamptz not null default now()
);
alter table waitlist add column if not exists lang text not null default 'en' check (lang in ('en', 'fr'));
-- One row per email the app tried to send: what kind, to whom (only a hash of the address), and how it went. It
-- counts sends for the caps in classeur/emails.py and answers "did my email leave?". Rows older than 30 days go.
create table if not exists mail_log (
  id       bigserial primary key,
  kind     text not null,
  to_hash  text not null,
  sent_at  timestamptz not null default now(),
  resend_id text,
  error    text
);
create index if not exists mail_log_to on mail_log (to_hash, sent_at);
alter table mail_log add column if not exists delivered_at timestamptz;
alter table mail_log add column if not exists opened_at timestamptz;
alter table mail_log add column if not exists clicked_at timestamptz;
alter table mail_log add column if not exists bounced_at timestamptz;
alter table mail_log add column if not exists complained_at timestamptz;
create index if not exists mail_log_resend on mail_log (resend_id) where resend_id is not null;

-- Resend webhook delivery log for Svix idempotency (superuser-only, no addresses or URLs stored).
create table if not exists resend_webhook_events (
  webhook_id  text primary key,
  event_type  text not null,
  resend_id   text,
  received_at timestamptz not null default now()
);
create index if not exists resend_webhook_events_received on resend_webhook_events (received_at desc);
-- What happened each day, in numbers only, kept after telemetry's 30 days are gone (classeur/admin_business.py fills
-- it from telemetry). A team's own days (questions, uploads, mails, sign_ins, citations) go when the team goes; the
-- public pages' days (visits, robots, access_requests) have no team. The owner's admin page reads it, as the
-- superuser: the app's own login gets nothing on it.
create table if not exists daily_counts (
  day     date not null,
  team_id bigint references teams on delete cascade,
  metric  text not null,
  n       int not null,
  unique nulls not distinct (day, team_id, metric)
);
-- The landing A/B test was retired (single landing page): drop its tables if an older database still has them.
drop table if exists landing_ab_pending, landing_ab;
create index if not exists users_team on users (team_id);
create index if not exists invites_user on invites (user_id);
create index if not exists sessions_user on sessions (user_id);
-- A person's mail-in address is <mail_in>@MAIL_IN_DOMAIN (classeur/mail_in.py). The database fills it for everyone,
-- old and new. The owner replaces a leaked one with: update users set mail_in = default where email = '…';
alter table users add column if not exists mail_in text not null unique
  default substr(md5(gen_random_uuid()::text), 1, 16);
-- Google's ID for the person, set at their first "Continue with Google" (classeur/google.py); null for everyone else.
alter table users add column if not exists google_sub text unique;
-- Preferred language (synced from the browser cookie) and opt-in for the summary email (weekly.py), monthly unless
-- the person picks weekly.
alter table users add column if not exists lang text not null default 'en' check (lang in ('en', 'fr'));
alter table users add column if not exists weekly_email boolean not null default true;
alter table users add column if not exists digest_every text not null default 'month' check (digest_every in ('week', 'month'));
-- Automated nudge emails: their own switch, and when the person last used the app or an AI app (5-minute grain).
alter table users add column if not exists nudge_email boolean not null default true;
alter table users add column if not exists last_seen_at timestamptz;

create table if not exists weekly_emails (
  id         bigserial primary key,
  user_id    bigint not null references users on delete cascade,
  week       date not null,  -- the Monday (for a monthly email, the month's first)
  status     text not null default 'sending' check (status in ('sending', 'sent', 'empty', 'limited', 'failed')),
  attempts   int not null default 0,
  sent_at    timestamptz,
  resend_id  text,
  message_id text,
  subject    text,
  content    jsonb not null default '{}',
  unique (user_id, week)
);
alter table weekly_emails add column if not exists delivered_at timestamptz;
alter table weekly_emails add column if not exists opened_at timestamptz;
alter table weekly_emails add column if not exists clicked_at timestamptz;
alter table weekly_emails add column if not exists bounced_at timestamptz;
alter table weekly_emails add column if not exists complained_at timestamptz;
alter table weekly_emails add column if not exists open_count int not null default 0;
alter table weekly_emails add column if not exists click_count int not null default 0;
alter table weekly_emails add column if not exists last_attempt_at timestamptz;
create index if not exists weekly_emails_resend on weekly_emails (resend_id) where resend_id is not null;
create table if not exists weekly_replies (
  id              bigserial primary key,
  weekly_email_id bigint not null references weekly_emails on delete cascade,
  document_id     bigint references documents on delete set null,
  message_id      text not null unique,
  verified        boolean not null,
  from_matches    boolean not null,
  status          text not null default 'waiting' check (status in ('waiting', 'processing', 'done', 'ignored', 'failed')),
  result          jsonb not null default '{}',
  received_at     timestamptz not null default now()
);

create table if not exists nudge_emails (
  id            bigserial primary key,
  user_id       bigint not null references users on delete cascade,
  email         text not null check (email in ('1a','1b','1c','2a','2b','4a','filed')),
  dedupe_key    text not null,             -- '1a' | '2a:<fact stable_key>' | '2b:<key>' | '4a:<key>' | 'filed:<document id>'
  fact_key      text,
  document_id   bigint references documents on delete set null,
  reply_to_id   bigint references nudge_emails on delete set null,  -- for 'filed': the nudge that was answered
  remind_on     date,                      -- 2a/4a: when the 2b reminder is due
  status        text not null default 'sending' check (status in ('queued','sending','sent','limited','failed')),
  attempts      int not null default 0,
  last_attempt_at timestamptz,
  sent_at       timestamptz,
  resend_id     text, message_id text, subject text,
  delivered_at timestamptz, opened_at timestamptz, clicked_at timestamptz,
  bounced_at timestamptz, complained_at timestamptz,
  created_at    timestamptz not null default now(),
  unique (user_id, dedupe_key)
);
create index if not exists nudge_emails_resend on nudge_emails (resend_id) where resend_id is not null;
do $$ begin
  if not exists (select from pg_constraint where conrelid = 'public.weekly_replies'::regclass
                 and conname = 'weekly_replies_status_check' and pg_get_constraintdef(oid) like '%processing%') then
    alter table weekly_replies drop constraint if exists weekly_replies_status_check;
    alter table weekly_replies add constraint weekly_replies_status_check
      check (status in ('waiting', 'processing', 'done', 'ignored', 'failed'));
  end if;
end $$;
create table if not exists dismissals (
  id         bigserial primary key,
  kind       text not null check (kind in ('gap', 'done', 'payment_suggestion')),
  series     jsonb,
  month      date,
  fact_key   text,
  user_id    bigint references users on delete set null,
  created_at timestamptz not null default now()
);
create table if not exists action_tokens (
  token_hash text primary key,
  user_id    bigint not null references users on delete cascade,
  action     jsonb not null,
  expires_at timestamptz not null default now() + interval '14 days',
  used_at    timestamptz
);

-- The team set on this connection, or null.
create or replace function current_team() returns bigint language sql stable as
  $$ select nullif(current_setting('classeur.team', true), '')::bigint $$;

-- What existed before teams becomes team 1. A new database gets an empty team 1 too: the owner's
-- (`python -m classeur.accounts invite "Me" me@example.com --admin --team 1`).
insert into teams (name) select 'Team 1' where not exists (select from teams);

do $$ declare t text; begin
  foreach t in array array['documents', 'elements', 'jobs', 'entities', 'records', 'facts', 'links', 'corrections',
                           'correction_proposals', 'correction_conflicts', 'payment_confirmations', 'translations',
                           'questions', 'weekly_emails', 'weekly_replies', 'nudge_emails', 'dismissals'] loop
    execute format('alter table %I add column if not exists team_id bigint references teams on delete cascade', t);
    if exists (select from pg_attribute where attrelid = ('public.' || t)::regclass and attname = 'team_id'
               and not attnotnull) then
      execute format('update %I set team_id = (select min(id) from teams) where team_id is null', t);
      execute format('alter table %I alter column team_id set default current_team(), '
                     'alter column team_id set not null', t);
    end if;
    execute format('alter table %I enable row level security, force row level security', t);
    -- (select …): worked out once per statement instead of once per row.
    if not exists (select from pg_policies where schemaname = 'public' and tablename = t and policyname = 'team_rows') then
      execute format('create policy team_rows on %I using (team_id = (select current_team())) '
                     'with check (team_id = (select current_team()))', t);
    end if;
  end loop;
end $$;

create index if not exists questions_team_source on questions (team_id, source, asked_at desc);

-- Bumps the version of the team set on the connection, and no other: classeur_app may only read teams, so the update
-- runs as the function's owner. No team set (the owner's tools): nothing matches, nothing changes. Once per
-- transaction, at commit (the triggers below are deferred): a big transaction pays for one update, and the team's row
-- is locked only at the very end, so no job holds it while waiting for another lock.
create or replace function bump_team_version() returns trigger
  language plpgsql security definer set search_path = pg_catalog, public, pg_temp as $$
  begin
    if current_setting('classeur.version_bumped', true) is distinct from public.current_team()::text then
      perform set_config('classeur.version_bumped', coalesce(public.current_team()::text, ''), true);
      update public.teams set data_version = data_version + 1 where id = public.current_team();
    end if;
    return null;
  end $$;
revoke all on function bump_team_version() from public;
grant execute on function bump_team_version() to classeur_app;
-- A document's status alone changing does not count: the workers write it often. Constraint triggers have no
-- "create or replace", so each is dropped first (which also removes the old statement-level one).
do $$ declare t text; begin
  foreach t in array array['records', 'entities', 'facts', 'links', 'payment_confirmations'] loop
    execute format('drop trigger if exists team_data_changed on %I', t);
    execute format('create constraint trigger team_data_changed after insert or update or delete on %I '
                   'deferrable initially deferred for each row execute function bump_team_version()', t);
  end loop;
end $$;
drop trigger if exists team_data_changed on documents;
create constraint trigger team_data_changed after insert or delete on documents
  deferrable initially deferred for each row execute function bump_team_version();

create unique index if not exists translations_team_lang_hash on translations (team_id, lang, source_hash);

create index if not exists elements_team_tsv on elements using gin (team_id, tsv);
create index if not exists elements_team_embed_key on elements (team_id, embed_key) where embedding is not null;
-- claim_job's line: the jobs waiting or being worked on, by stage and team.
create index if not exists jobs_waiting on jobs (stage, team_id) where status in ('queued', 'running');
create index if not exists documents_team_filename on documents using gin (team_id, filename gin_trgm_ops);

-- Older statements already carry the account owner on the primary record.
update records b set own_entity = s.own_entity from records s
  where b.type = 'bank_line' and b.own_entity is null and s.type in ('bank_statement','statement')
    and s.document_id = b.document_id and s.team_id = b.team_id and s.own_entity is not null;
delete from links l using records i, records b
  where l.type='paid_by' and i.id=l.from_record and b.id=l.to_record and i.own_entity<>b.own_entity;

-- A bank export can overlap another statement. Preserve separate identical charges printed on the same
-- statement. When a bank supplies transaction references, those distinguish same-day equal payments.
create or replace function payment_reference(f jsonb, amount numeric, currency text) returns text
language sql immutable as $$
  select case when nullif(trim(f->>'transaction_id'),'') is not null then
    'bank-ref:' || jsonb_build_array(nullif(upper(regexp_replace(f->>'account_id','[[:space:]]','','g')),''),
                                      trim(f->>'transaction_id'),amount,currency)::text end $$;
create or replace view overlapping_bank_lines with (security_invoker = true) as
  with lines as (
    select id, document_id, team_id, own_entity, amount_gross, currency,
           (occurred_at at time zone 'UTC')::date as day,
           lower(regexp_replace(trim(coalesce(fields->>'label','')), '[[:space:]]+', ' ', 'g')) as label,
           nullif(upper(regexp_replace(fields->>'account_id','[[:space:]]','','g')),'') as account,
           nullif(trim(fields->>'transaction_id'),'') as reference
    from records where type='bank_line'
  ), numbered as (
    select l.id, l.document_id, l.team_id, l.own_entity, l.amount_gross, l.currency, l.day, l.label,
           l.account, l.reference, row_number() over (
             partition by l.team_id,l.document_id,l.amount_gross,l.currency,l.day,l.label order by l.id
           ) as occurrence from lines l
  )
  select a.team_id, a.id, b.id as other_id from numbered a join numbered b
    on a.team_id=b.team_id and a.document_id<>b.document_id and a.id<>b.id and a.currency=b.currency and a.amount_gross=b.amount_gross
    and (a.own_entity is null or b.own_entity is null or a.own_entity=b.own_entity)
    and (a.account is null or b.account is null or a.account=b.account)
    and case when a.reference is not null and b.reference is not null then a.reference=b.reference
             else a.day is not distinct from b.day and a.label=b.label
                  and a.occurrence=b.occurrence end;

-- Earlier automatic runs could use two copies of a debit for different invoices. Ambiguous links
-- are removed; duplicate links for the same invoice/line retain their first source.
delete from links l using links other, overlapping_bank_lines d
  where l.type='paid_by' and other.type='paid_by' and l.to_record=d.id and other.to_record=d.other_id
    and (l.from_record<>other.from_record or l.id>other.id);
delete from links l using links earlier
  where l.type='paid_by' and earlier.type='paid_by' and l.from_record=earlier.from_record
    and l.to_record=earlier.to_record and l.id>earlier.id;
delete from links l using links other
  where l.type='paid_by' and other.type='paid_by'
    and ((l.from_record=other.from_record and l.to_record<>other.to_record)
         or (l.to_record=other.to_record and l.from_record<>other.from_record));
create unique index if not exists links_one_paid_invoice on links (from_record) where type='paid_by';
create unique index if not exists links_one_paid_line on links (to_record) where type='paid_by';

-- Private shared queries. Only the two filtered, security-barrier interfaces below are granted to callers.
create or replace view payment_evidence_rows as
  select i.team_id, i.id as invoice_id, b.id as bank_line_id, b.document_id, null::bigint as confirmation_id,
         b.fields->>'label' as label, b.occurred_at, b.amount_gross as bank_amount, b.currency as bank_currency,
         abs(b.amount_gross) as bank_allocated,
         case when b.currency=i.currency then abs(b.amount_gross) else i.amount_gross end as invoice_amount,
         i.currency as invoice_currency,
         true as applies
  from links l join records i on i.id=l.from_record join records b on b.id=l.to_record
  where l.type='paid_by' and i.team_id=b.team_id and i.team_id=l.team_id
    and ((b.currency=i.currency and abs(b.amount_gross)=i.amount_gross)
         or (b.currency<>i.currency and i.amount_gross>0))
    and ((b.amount_gross<0 and i.direction='received') or (b.amount_gross>0 and i.direction='sent'))
    and (i.own_entity is null or b.own_entity is null or i.own_entity=b.own_entity)
  union all
  select c.team_id, i.id, b.id, c.bank_document, c.id, c.bank_label, c.bank_date, c.bank_amount,
         c.bank_currency, c.bank_allocated, c.invoice_amount, c.invoice_currency,
         coalesce(i.type in ('invoice','receipt') and i.direction=c.invoice_direction and i.currency=c.invoice_currency and i.amount_gross>0
                  and b.currency=c.bank_currency and b.amount_gross=c.bank_amount
                  and (i.own_entity is null or b.own_entity is null or i.own_entity=b.own_entity), false)
  from payment_confirmations c
  join records i on i.team_id=c.team_id and i.document_id=c.invoice_document and i.type<>'bank_line'
  left join lateral (
    select r.id,r.currency,r.amount_gross,r.own_entity from records r
    where r.team_id=c.team_id and r.document_id=c.bank_document and r.type='bank_line'
      and c.bank_key in (r.stable_key, payment_reference(r.fields,r.amount_gross,r.currency))
    order by r.id limit 1
  ) b on true;

create or replace view invoice_payment_rows as
  select i.team_id, i.id as invoice_id, i.document_id, i.currency, p.paid_amount,
         case when i.type in ('invoice','receipt') and i.amount_gross>0 then greatest(i.amount_gross-p.paid_amount, 0) end as remaining_amount,
         case when p.paid_amount=0 then 'unmatched' when p.paid_amount>=i.amount_gross then 'paid'
              else 'partial' end as payment_status,
         case when p.paid_amount>=i.amount_gross and p.paid_amount>0 then p.last_payment end as paid_on
  from records i cross join lateral (
    select coalesce(sum(e.invoice_amount),0) as paid_amount, max(e.occurred_at) as last_payment
    from payment_evidence_rows e where e.team_id=i.team_id and e.invoice_id=i.id and e.applies
  ) p where i.type in ('invoice','receipt') or (i.type<>'bank_line' and exists (
      select from payment_confirmations c where c.team_id=i.team_id and c.invoice_document=i.document_id));

create or replace view payment_evidence with (security_barrier = true) as
  select team_id, invoice_id, bank_line_id, document_id, confirmation_id, label, occurred_at,
         bank_amount, bank_currency, bank_allocated, invoice_amount, invoice_currency, applies
  from payment_evidence_rows where team_id=(select current_team());
create or replace view invoice_payments with (security_barrier = true) as
  select team_id, invoice_id, document_id, currency, paid_amount, remaining_amount, payment_status, paid_on
  from invoice_payment_rows where team_id=(select current_team());

-- Two teams may hold the same file, and neither learns the other has it: a file is unique inside its team only.
-- (documents.sha256 is declared unique at the top of this file; that constraint goes here.)
do $$ declare c name; begin
  for c in select conname from pg_constraint  -- whatever its name: left in place, an upload would tell one team
           where conrelid = 'public.documents'::regclass and contype = 'u'  -- that another already holds the file
             and conkey = array(select attnum from pg_attribute
                                where attrelid = 'public.documents'::regclass and attname = 'sha256')
  loop execute format('alter table documents drop constraint %I', c); end loop;
end $$;
create unique index if not exists documents_team_sha256 on documents (team_id, sha256);

grant select, insert, update, delete on documents, elements, jobs, entities, records, facts, links, corrections,
  correction_proposals, correction_conflicts, payment_confirmations, translations to classeur_app;
grant select on current_facts, payment_evidence, invoice_payments, overlapping_bank_lines to classeur_app;
grant usage on sequence documents_id_seq, elements_id_seq, jobs_id_seq, entities_id_seq, records_id_seq, facts_id_seq,
  links_id_seq, corrections_id_seq, correction_proposals_id_seq, payment_confirmations_id_seq, translations_id_seq to classeur_app;
grant select, insert on questions to classeur_app;
grant usage on sequence questions_id_seq to classeur_app;
revoke insert, update, delete on weekly_emails from classeur_app;
grant select on weekly_emails to classeur_app;
grant select, insert, update on weekly_replies to classeur_app;
grant select, insert on nudge_emails to classeur_app;
grant select, insert, delete on dismissals to classeur_app;
grant usage on sequence weekly_replies_id_seq, nudge_emails_id_seq, dismissals_id_seq to classeur_app;
-- Sign-in: it reads who someone is, counts wrong passwords, uses up invites, and opens and ends sessions. Teams,
-- people and invites are made and removed by the owner's command (classeur.accounts), as the superuser.
-- action_tokens is superuser-only (looked up strictly by 256-bit token hash in weekly_actions).
grant select on teams, team_billing to classeur_app;
-- Only the columns sign-in writes: it can't make anyone an admin or move them to another team.
revoke all on action_tokens from classeur_app;
revoke update on users, invites from classeur_app;
grant select on users, invites to classeur_app;
grant update (password_hash, failed_logins, locked_until, first_visit_done, lang, weekly_email, digest_every, nudge_email, last_seen_at) on users to classeur_app;
grant update (used_at) on invites to classeur_app;
grant select, insert, delete on sessions to classeur_app;
grant select, insert, update, delete on oauth_clients, oauth_pending_requests, oauth_grants, oauth_auth_codes,
  oauth_tokens to classeur_app;
grant usage on sequence oauth_grants_id_seq to classeur_app;
grant select, insert, update, delete on app_sign_ins to classeur_app;
-- The landing page's form adds an address and counts the last hour's, which is its flood cap. It can't read who is on
-- the list: a hole in the app would not hand out the addresses.
grant insert on waitlist to classeur_app;
grant select (created_at) on waitlist to classeur_app;
grant select, insert, delete on mail_log to classeur_app;
grant update (resend_id, error) on mail_log to classeur_app;
grant usage on sequence mail_log_id_seq to classeur_app;
-- Resolution, corrections and "who I am" take this lock, one per team (resolve.py, corrections.py); the block above
-- took advisory locks away from every login.
grant execute on function pg_advisory_xact_lock(int, int) to classeur_app;
grant execute on function pg_try_advisory_xact_lock(int, int) to classeur_app;

-- Idempotent check-constraint updates for existing databases:
-- 1) corrections.kind adds remove_entity and confirm_payment.
-- 2) correction_proposals.kind adds confirm_payment.
-- 3) dismissals.kind adds payment_suggestion (Home suggested payment dismissals).
do $$ begin
  if not exists (select from pg_constraint where conrelid = 'public.corrections'::regclass
                 and conname = 'corrections_kind_check'
                 and pg_get_constraintdef(oid) like '%confirm_payment%') then
    alter table corrections drop constraint if exists corrections_kind_check;
    alter table corrections add constraint corrections_kind_check
      check (kind in ('correct_record', 'state_fact', 'retract_fact', 'merge_entities', 'remove_entity', 'confirm_payment', 'revoke'));
  end if;
  if not exists (select from pg_constraint where conrelid = 'public.correction_proposals'::regclass
                 and conname = 'correction_proposals_kind_check'
                 and pg_get_constraintdef(oid) like '%confirm_payment%') then
    alter table correction_proposals drop constraint if exists correction_proposals_kind_check;
    alter table correction_proposals add constraint correction_proposals_kind_check
      check (kind in ('correct_record', 'state_fact', 'retract_fact', 'merge_entities', 'confirm_payment'));
  end if;
  if not exists (select from pg_constraint where conrelid = 'public.dismissals'::regclass
                 and conname = 'dismissals_kind_check'
                 and pg_get_constraintdef(oid) like '%payment_suggestion%') then
    alter table dismissals drop constraint if exists dismissals_kind_check;
    alter table dismissals add constraint dismissals_kind_check
      check (kind in ('gap', 'done', 'payment_suggestion'));
  end if;
end $$;

-- Workers. A worker has to find work across teams and then read documents inside one team. These four functions
-- run with their owner's rights (the superuser who applies this file, so no row rule) and give back ids and counts,
-- never content. After a claim the worker sets the job's team on its connection and does the rest under the row rule.
-- Next in line: the team with the fewest jobs of this stage being worked on (one team's 1,000 files never hold up
-- another's one), then PDFs and photos (they go on to the GPU, which takes minutes to rent), then the oldest.
create or replace function claim_job(p_stage text, p_worker text, p_delay double precision)
  returns table (id bigint, document_id bigint, attempts int, team_id bigint)
  language sql security definer set search_path = pg_catalog, public, pg_temp as $$
    update public.jobs j set status = 'running', worker = p_worker, attempts = j.attempts + 1, updated_at = now()
    where j.id = (select q.id from public.jobs q join public.documents d on d.id = q.document_id
                  where q.stage = p_stage and q.status = 'queued'
                    and q.updated_at <= now() - make_interval(secs => q.attempts * p_delay)
                  order by (select count(*) from public.jobs r
                            where r.stage = p_stage and r.status = 'running' and r.team_id = q.team_id),
                           d.filename !~* '\.(pdf|png|jpe?g|webp)$', q.id
                  for update of q skip locked limit 1)
    returning j.id, j.document_id, j.attempts, j.team_id $$;

-- At worker start: jobs left 'running' were interrupted. Requeued, or failed with their documents once they have
-- used p_max attempts. Returns how many.
create or replace function reset_running(p_stage text, p_max int, p_error text) returns bigint
  language sql security definer set search_path = pg_catalog, public, pg_temp as $$
    with reset as (
      update public.jobs j set status = case when j.attempts >= p_max then 'failed' else 'queued' end,
                               error = case when j.attempts >= p_max then p_error else j.error end,
                               updated_at = now()
      where j.stage = p_stage and j.status = 'running'
      returning j.document_id, j.status),
    failed_documents as (
      update public.documents d set status = 'failed', error = p_error
      where d.id in (select r.document_id from reset r where r.status = 'failed'))
    select count(*) from reset $$;

-- The teams that have elements still without a vector, for the vector watcher.
create or replace function teams_with_unembedded() returns setof bigint
  language sql stable security definer set search_path = pg_catalog, public, pg_temp as $$
    select distinct e.team_id from public.elements e
    where e.embedding is null and not e.embed_skip and btrim(e.text) <> '' order by 1 $$;

-- The OCR worker rents a GPU for vectors alone once this many passages (not spreadsheet rows) wait, in every team.
-- Counts no further than p_min, so asking every 2 s stays cheap however big the backlog.
create or replace function embed_waiting(p_min int) returns boolean
  language sql stable security definer set search_path = pg_catalog, public, pg_temp as $$
    select count(*) >= p_min from (select from public.elements e
      where e.embedding is null and not e.embed_skip and btrim(e.text) <> '' and e.kind <> 'row' limit p_min) x $$;

-- The GPU queue's size, every team's, for the OCR worker's renting: scans waiting, scans being read, and the pages of
-- both (a photo counts as one).
drop function if exists waiting_jobs(text[]);
create or replace function ocr_queue() returns table (queued bigint, running bigint, pages bigint)
  language sql stable security definer set search_path = pg_catalog, public, pg_temp as $$
    select count(*) filter (where j.status = 'queued'), count(*) filter (where j.status = 'running'),
           coalesce(sum(greatest(jsonb_array_length(coalesce(d.parsed->'ocr_pages', '[]')), 1)), 0)::bigint
    from public.jobs j join public.documents d on d.id = j.document_id
    where j.stage = 'ocr' and j.status in ('queued', 'running') $$;

-- The GPU queue, every team's (GPU_AUTOSCALE=on). The oldest text PDF queued p_handover seconds goes to the fallback
-- worker's Docling, once per document and one at a time (only while the fallback has none), so a GPU that comes up
-- later still has the rest to read; it starts over at attempt 0. Scans never give up here: they wait for a GPU, which
-- the OCR worker keeps renting. Rows are locked as claim_job locks them, so a job the OCR worker is claiming right
-- now is left alone.
drop function if exists sweep_ocr_queue(double precision, double precision);
create or replace function sweep_ocr_queue(p_handover double precision) returns bigint
  language sql security definer set search_path = pg_catalog, public, pg_temp as $$
    with moved as (
      update public.jobs j set stage = 'fallback', attempts = 0, updated_at = now()
      where j.id = (select q.id from public.jobs q join public.documents d on d.id = q.document_id
                    where q.stage = 'ocr' and q.status = 'queued'
                      and q.updated_at <= now() - make_interval(secs => p_handover)
                      and coalesce((d.parsed->>'text_pages')::int, 0) > 0 and d.parsed->'fallback_done' is null
                      and not exists (select from public.jobs f where f.stage = 'fallback'
                                      and f.status in ('queued', 'running'))
                    order by q.id for update of q skip locked limit 1)
      returning j.id)
    select count(*) from moved $$;

revoke all on function claim_job(text, text, double precision), reset_running(text, int, text),
  teams_with_unembedded(), embed_waiting(int), ocr_queue(), sweep_ocr_queue(double precision) from public;
grant execute on function claim_job(text, text, double precision), reset_running(text, int, text),
  teams_with_unembedded(), embed_waiting(int), ocr_queue(), sweep_ocr_queue(double precision) to classeur_app;

-- Deleting a document: which of these stored files any team still holds, so a file another team also uploaded stays
-- on disk. Hashes in, hashes out: never content, never which team.
create or replace function files_in_use(p_sha256 text[]) returns setof text
  language sql stable security definer set search_path = pg_catalog, public, pg_temp as $$
    select distinct d.sha256 from public.documents d where d.sha256 = any(p_sha256) $$;
revoke all on function files_in_use(text[]) from public;
grant execute on function files_in_use(text[]) to classeur_app;

-- Under RLS PostgreSQL cannot push ILIKE or @@ through a policy into its index. This app-only lookup applies the
-- same team restriction to each branch, returning only matching IDs. Passage text is read under the usual RLS.
create or replace function archive_hits(p_query text) returns table(document_id bigint, element_id bigint)
  language sql stable strict security definer set search_path = pg_catalog, pg_temp as $$
    select hits.doc, min(hits.element) from (
      select d.id as doc, null::bigint as element from public.documents d
      where p_query ~ '[[:alnum:]]{3}' and d.team_id = (select public.current_team()) and d.filename ilike
        ('%' || replace(replace(replace(p_query, '!', '!!'), '%', '!%'), '_', '!_') || '%') escape '!'
      union all
      -- A short or punctuation-only substring has no usable trigrams. Search only this team's filenames.
      select d.id, null::bigint from public.documents d
      where p_query !~ '[[:alnum:]]{3}' and d.team_id = (select public.current_team())
        and strpos(lower(d.filename), lower(p_query)) > 0
      union all
      select e.document_id, e.id from public.elements e
      where e.team_id = (select public.current_team()) and e.tsv @@ plainto_tsquery('simple', p_query)
    ) hits group by hits.doc $$;
revoke all on function archive_hits(text) from public;
grant execute on function archive_hits(text) to classeur_app;

-- An invite made from the waiting list has no name: the person gives one when they choose their password. This is the
-- only way the app's login names anyone, and only someone who has no name yet. The team made for them, called by
-- their address until then, takes the name too.
create or replace function name_invited(p_user bigint, p_name text) returns void
  language sql security definer set search_path = pg_catalog, public, pg_temp as $$
    update public.teams t set name = p_name from public.users u
    where u.id = p_user and u.name = '' and t.id = u.team_id and t.name = u.email;
    update public.users set name = p_name where id = p_user and name = '' $$;
revoke all on function name_invited(bigint, text) from public;
grant execute on function name_invited(bigint, text) to classeur_app;

-- What any login could otherwise use to watch another team at work, or to signal to it: who is connected right now
-- (pg_stat_activity names the other team's model login while it chats), the live read and write counters of every
-- table, who holds which lock, messages between sessions, and the transaction counter a read-only session can move.
-- Also the write-ahead log: pg_logical_emit_message moves its position from a read-only session and another login
-- reads it back, which makes a counter two teams' models could pass numbers through (review, 2026-11-25).
-- Only where public still has the right, so a second run writes nothing.
do $$ declare f regprocedure; begin
  for f in select p.oid::regprocedure from pg_proc p join pg_namespace n on n.oid = p.pronamespace
           where n.nspname = 'pg_catalog' and p.prokind = 'f' and has_function_privilege('public', p.oid, 'execute')
             and (p.proname like 'pg\_stat\_get\_%'
                  or p.proname in ('pg_lock_status', 'pg_blocking_pids', 'pg_safe_snapshot_blocking_pids',
                                   'pg_notify', 'pg_listening_channels', 'pg_notification_queue_usage',
                                   'txid_current', 'pg_current_xact_id', 'pg_export_snapshot',
                                   'pg_logical_emit_message', 'pg_tablespace_size', 'pg_database_size',
                                   'pg_total_relation_size', 'pg_relation_size', 'pg_table_size', 'pg_indexes_size',
                                   'pg_current_wal_lsn', 'pg_current_wal_insert_lsn', 'pg_current_wal_flush_lsn',
                                   'pg_current_snapshot', 'txid_current_snapshot', 'pg_control_checkpoint',
                                   'set_config'))
  loop execute format('revoke execute on function %s from public', f); end loop;
  execute 'grant execute on function pg_catalog.set_config(text, text, boolean) to classeur_app';
end $$;

-- The chat model's SQL (phase 5b, and teams): it sees one schema of views and nothing else. The SQL it writes could
-- change any setting, so its team comes from who logged in: each team has its own login, agent_<database>_t<team id>
-- (made by db.ensure_agent_login), and every view shows only that team's rows. Only a superuser can change
-- session_user. The database's name is part of the login because logins are shared by every database on the server.
create schema if not exists agent_a;
create or replace function agent_a.team() returns bigint language sql stable set search_path = pg_catalog as $$
  select case when starts_with(session_user, 'agent_' || current_database() || '_t')
                   and substr(session_user, length('agent_' || current_database() || '_t') + 1) ~ '^[0-9]+$'
              then substr(session_user, length('agent_' || current_database() || '_t') + 1)::bigint end $$;

-- security_barrier: nothing the model writes runs on a row before the team filter has passed it. On a plain view,
-- `where text::int > 0` fails on another team's row and the error message quotes that row.
-- (select …): the team is worked out once per statement instead of once per row.
create or replace view agent_a.documents with (security_barrier = true) as
  select id, parent_id, filename, mime, kind, method, status, created_at from public.documents
  where team_id = (select agent_a.team());
create or replace view agent_a.elements with (security_barrier = true) as
  select id, document_id, kind, text, page, locator from public.elements
  where team_id = (select agent_a.team());
create or replace view agent_a.entities with (security_barrier = true) as
  select id, kind, name, is_me, identifiers, aliases, attributes from public.entities
  where team_id = (select agent_a.team());
create or replace view agent_a.records with (security_barrier = true) as
  select id, document_id, type, occurred_at, counterparty, direction, amount_net, amount_tax, amount_gross,
         currency, fields, sources, confidence, own_entity
  from public.records
  where team_id = (select agent_a.team());
create or replace view agent_a.facts with (security_barrier = true) as
  select id, subject, predicate, object, value, happens_at, stated_at, record_id, source, confidence, title
  from public.facts
  where team_id = (select agent_a.team());
create or replace view agent_a.links with (security_barrier = true) as
  select id, type, from_entity, from_record, to_entity, to_record, record_id, source, confidence
  from public.links
  where team_id = (select agent_a.team());
-- The same rows as public.current_facts, read from the table: that view now runs with its caller's rights.
create or replace view agent_a.current_facts with (security_barrier = true) as
  select distinct on (subject, predicate, object)
    id, subject, predicate, object, value, happens_at, stated_at, record_id, source, confidence, title
  from public.facts
  where team_id = (select agent_a.team())
  order by subject, predicate, object, stated_at desc nulls last, id desc;
create or replace view agent_a.invoice_payments with (security_barrier = true) as
  select invoice_id, document_id, currency, paid_amount, remaining_amount, payment_status, paid_on
  from public.invoice_payment_rows where team_id = (select agent_a.team());
create or replace view agent_a.payment_evidence with (security_barrier = true) as
  select invoice_id, bank_line_id, document_id, label, occurred_at, bank_amount, bank_currency,
         bank_allocated, invoice_amount, invoice_currency, (confirmation_id is not null) as confirmed
  from public.payment_evidence_rows where team_id = (select agent_a.team()) and applies;

-- Every team's model login is a member of this group, and reads the views through it.
do $$ begin
  create role agents nologin;
exception when duplicate_object then null; end $$;
grant usage on schema agent_a to agents;
grant select on all tables in schema agent_a to agents;
-- The app lists the views' columns in the model's prompt (information_schema shows only what a login may read).
-- Through the views it reads nothing: it is no team's model login.
grant select on all tables in schema agent_a to classeur_app;

-- agent_a, the one login every chat used before teams, reads nothing here any more. The login itself stays: logins
-- are shared by the whole server, and a database not yet migrated still chats through it.
do $$ begin
  if exists (select from pg_roles where rolname = 'agent_a') then
    revoke all on all tables in schema agent_a from agent_a;
    revoke all on schema agent_a from agent_a;
  end if;
end $$;

-- Excel files the chat made for a team (classeur/exports.py). The bytes live in DATA_DIR/exports/<id>.xlsx, never in
-- files/, whose clean-up removes bytes no document holds. A row is never deleted while its team lives: Free's two
-- sample files count for the life of the team, so a purge (expired, or a source document deleted) empties the row and
-- removes the file instead. The row is made first ('building'), so two requests at once can't both take the last free
-- file; a failed build gives its place back ('failed'). Not in agent_a: the model never reads this table.
create table if not exists generated_files (
  id           text primary key,                -- random, in the download link
  team_id      bigint not null default current_team() references teams on delete cascade,
  user_id      bigint references users on delete set null,
  kind         text not null,                   -- expenses, pnl, custom, zip
  status       text not null default 'building' check (status in ('building', 'ready', 'failed')),
  filename     text not null,
  bytes        bigint,
  sha256       text,
  params       jsonb not null default '{}',     -- what was asked: {"date_from": …, "date_to": …}
  sources      bigint[] not null default '{}',  -- the documents it read, in the order the zip numbers them
  summary      jsonb not null default '{}',     -- what the card shows: rows, currencies
  data_version bigint,                          -- teams.data_version when it was read
  created_at   timestamptz not null default now(),
  expires_at   timestamptz not null,
  purged_at    timestamptz
);
create index if not exists generated_files_team on generated_files (team_id, created_at desc);
create index if not exists generated_files_sources on generated_files using gin (sources) where purged_at is null;
alter table generated_files enable row level security, force row level security;
do $$ begin
  if not exists (select from pg_policies where schemaname = 'public' and tablename = 'generated_files'
                 and policyname = 'team_rows') then
    create policy team_rows on generated_files using (team_id = (select current_team()))
      with check (team_id = (select current_team()));
  end if;
end $$;
grant select, insert, update on generated_files to classeur_app;
