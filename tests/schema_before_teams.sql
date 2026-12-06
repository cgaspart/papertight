create extension if not exists vector;
create extension if not exists pg_trgm;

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
-- The embed worker looks for elements without a vector every second.
create index if not exists elements_unembedded on elements (id) where embedding is null and btrim(text) <> '';
create index if not exists documents_parent_id on documents (parent_id);

-- Memory A (phase 3). The model's answer is kept, so resolution re-runs from it for free.
alter table documents add column if not exists extraction jsonb;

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
create or replace view current_facts as
  select distinct on (subject, predicate, object)
    id, subject, predicate, object, value, happens_at, stated_at, record_id, source, confidence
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

-- The chat agent's own login (phase 5b): it sees one schema of views and nothing else.
-- Roles are shared by every database on the server, so the app and the tests may both get here at once.
do $$ begin
  create role agent_a login nosuperuser noinherit nocreatedb nocreaterole nobypassrls connection limit 5;
exception when duplicate_object then null; end $$;
alter role agent_a set statement_timeout = '5s';
alter role agent_a set search_path = agent_a;
alter role agent_a set temp_file_limit = '64MB';

create schema if not exists agent_a;
create or replace view agent_a.documents as
  select id, parent_id, filename, mime, kind, method, status, created_at from public.documents;
create or replace view agent_a.elements as
  select id, document_id, kind, text, page, locator from public.elements;
create or replace view agent_a.entities as
  select id, kind, name, is_me, identifiers, aliases, attributes from public.entities;
create or replace view agent_a.records as
  select id, document_id, type, occurred_at, counterparty, direction, amount_net, amount_tax, amount_gross,
         currency, fields, sources, confidence, own_entity
  from public.records;
create or replace view agent_a.facts as
  select id, subject, predicate, object, value, happens_at, stated_at, record_id, source, confidence
  from public.facts;
create or replace view agent_a.links as
  select id, type, from_entity, from_record, to_entity, to_record, record_id, source, confidence
  from public.links;
create or replace view agent_a.current_facts as
  select id, subject, predicate, object, value, happens_at, stated_at, record_id, source, confidence
  from public.current_facts;

grant usage on schema agent_a to agent_a;
grant select on all tables in schema agent_a to agent_a;

-- What any login could otherwise call or create: large objects, sleeping, advisory locks, temporary tables.
do $$ declare f regprocedure; begin
  for f in select p.oid::regprocedure from pg_proc p join pg_namespace n on n.oid = p.pronamespace
           where n.nspname = 'pg_catalog'
             and (p.proname like 'lo\_%' or p.proname like 'pg\_%advisory%'
                  or p.proname in ('loread', 'lowrite', 'pg_sleep'))
  loop execute format('revoke execute on function %s from public', f); end loop;
  execute format('revoke temporary on database %I from public', current_database());
end $$;

-- Chat corrections for Memory A (phase 5c): stable keys on derived rows, an append-only ledger, pending proposals,
-- and visible replay conflicts. None of these columns or tables are exposed to agent_a.
alter table records add column if not exists stable_key text;
alter table facts   add column if not exists stable_key text;
create index if not exists records_stable_key on records (stable_key) where stable_key is not null;
create index if not exists facts_stable_key   on facts   (stable_key) where stable_key is not null;

create table if not exists corrections (
  id          bigserial primary key,
  kind        text not null check (kind in ('correct_record', 'state_fact', 'retract_fact', 'merge_entities', 'revoke')),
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
  kind          text not null check (kind in ('correct_record', 'state_fact', 'retract_fact', 'merge_entities')),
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
