// Every call the app makes to the server. The contract is docs/api.md.
import { getCopy } from './i18n'
import { getLang, type Lang } from './lang'

export type BillingPlan = 'free' | 'essential' | 'pro'
export type BillingInterval = 'month' | 'year'
export type BillingInfo = {
  plan: BillingPlan
  source: 'free' | 'polar' | 'override'
  interval: BillingInterval | null
  status: string
  cancel_at_period_end: boolean
  current_period_end: string | null
  override_until: string | null
  has_portal: boolean
  /** 'founding' while the test phase's Founding plan is the only plan offered. */
  offer?: 'founding' | null
  /** The live subscription is the Founding plan (Pro, yearly, at the Essential price). */
  founding?: boolean
}

/** This month against the plan (GET /api/usage). `limit` is null while billing is off: nothing is capped. */
export type CheckoutSource = 'plan' | 'meter' | 'held' | 'chat' | 'nudge' | 'landing' | 'weekly_email'
export type Meter = { used: number; limit: number | null }
export type Usage = { plan: BillingPlan; documents: Meter; questions: Meter; held: number; resets_at: string }

export type AuthConfig = {
  signups_enabled: boolean
  google_enabled: boolean
  mail_out_enabled: boolean
}

export type Session = {
  user: { id: number; name: string; email: string; is_admin: boolean; first_visit_done: boolean; has_password: boolean }
  team: { id: number; name: string }
  weekly_email: boolean
  weekly_email_enabled?: boolean
  digest_every: 'week' | 'month'
  corrections_enabled: boolean
  shared_team?: boolean
  telemetry_enabled?: boolean
  mail_in?: string
  /** The address to paste into an AI app; only when MCP is on for the team. */
  mcp_url?: string
  billing?: BillingInfo
}

export type OAuthRequest = { client_name: string; client_host: string; email: string; write_offered: boolean; refused: null | 'team' | 'apps' }
export type Grant = { id: number; client_name: string; client_host: string; scopes: string[]; created_at: string; last_used_at: string | null }

export type Status = 'queued' | 'parsing' | 'ocr' | 'extracting' | 'done' | 'failed' | 'unsupported' | 'held'
export type Direction = 'sent' | 'received' | null
/** Where the reading is (docs/api.md). `first_glance` only appears in `steps`, always done. */
export type Stage = 'unboxing' | 'first_glance' | 'warming' | 'in_line' | 'deep_read' | 'connecting' | 'ready' | 'failed' | 'unsupported' | 'held'
export type Progress = { done: number; total: number }
export type Staged = { stage: Stage; steps: Stage[]; progress: Progress | null; stage_since: string | null }
export type Doc = {
  id: number; filename: string; status: Status; created_at: string; type: string | null; direction: Direction
  /** From what was read in it: its own date, its total and who it is with. Null until it is read, or when it has none. */
  occurred_at: string | null; amount_gross: number | null; currency: string | null; counterparty_name: string | null
} & Staged
export type DocList = { documents: Doc[]; busy: boolean; total: number; read: number }
export type ArchiveDoc = Doc & {
  archive_date: string; date_source: 'document' | 'upload'
  match: { document_id: number; element_id: number; text: string } | null
}
export type ArchivePage = {
  documents: ArchiveDoc[]
  total: number
  next_cursor: string | null
  folders: Record<string, number>
  periods: { year: number; month: number; count: number }[]
}

export type Fields = { number?: string; summary?: string; type_label?: string; label?: string; truncated?: boolean }
export type PaymentStatus = 'unmatched' | 'partial' | 'paid'
export type PaymentSummary = { payment_status: PaymentStatus | null; paid_amount: number; remaining_amount: number | null }
export type PaymentLine = {
  bank_line_id: number; document_id: number; filename: string; label: string | null
  occurred_at: string | null; bank_amount: number; bank_currency: string; available_amount: number
}
export type InvoicePayments = {
  status: PaymentStatus; currency: string | null; paid_amount: number; remaining_amount: number | null
  payments: (Omit<PaymentLine, 'available_amount' | 'bank_line_id'> & {
    bank_line_id: number | null; confirmation_id: number | null; invoice_amount: number; invoice_currency: string
    bank_allocated: number; applies: boolean; source: 'automatic' | 'manual'
  })[]
}
export type DocRecord = {
  id: number; type: string; occurred_at: string | null; direction: Direction
  amount_net: number | null; amount_tax: number | null; amount_gross: number | null; currency: string | null
  fields: Fields; counterparty: number | null; counterparty_name: string | null; counterparty_is_me: boolean | null; own_name: string | null
} & PaymentSummary
export type BankLine = {
  id: number; occurred_at: string | null; amount_gross: number | null; currency: string | null; fields: Fields
  invoice_doc: number | null; invoice_number: string | null
  invoices: { document_id: number; number: string | null }[]
}
export type DocDetail = {
  document: { id: number; filename: string; mime: string | null; status: Status; is_pdf: boolean } & Staged
  parent: { id: number; filename: string } | null
  children: { id: number; filename: string; status: Status }[]
  linked: { document_id: number; filename: string }[]
  elements: { id: number; kind?: string; page: number | null; text: string }[]
  records: DocRecord[]
  lines: BankLine[]
  directed: string[]
}

export type Me = { id?: number; kind: string; name: string; aliases: string[]; identifiers: string; owned_by: string | null }
export type Identity = { entities: Me[]; conflicts?: number }

/** `waiting`: the invoices you sent them in the last 12 months that no payment was found for. */
export type EntityRow = { id: number; kind: string; name: string; records: number; latest: string | null; waiting: number }
export type Fact = {
  id: number; title?: string | null; description?: string | null; value: string | null
  predicate: string; happens_at: string | null; source: number | null; document_id: number | null
  stable_key?: string | null
}
export type MissingSeries =
  | { kind: 'invoice'; direction: 'received' | 'sent'; own: Record<string, unknown> | null; party: Record<string, unknown> }
  | { kind: 'statement'; account: string }
export type Missing = { series: MissingSeries; name: string; months: string[] }
export type Invoice = {
  id: number; type: string; occurred_at: string | null; amount_gross: number | null; currency: string | null
  fields: Fields; document_id: number; seen: Direction; paid_on: string | null
} & PaymentSummary
export type Sum = { currency: string; total: number }
export type EntityDetail = {
  entity: { id: number; kind: string; name: string; is_me: boolean; identifiers: Record<string, string | string[]>; aliases: string[] }
  upcoming: Fact[]
  invoices: Invoice[]
  totals: { received: Sum[]; sent: Sum[] }
  others: { id: number; type: string; occurred_at: string | null; direction: Direction; amount_gross: number | null; currency: string | null; fields: Fields; document_id: number }[]
}
export type SuggestedMatch = {
  key: string
  invoice_id: number
  invoice_doc_id: number
  invoice_filename: string
  invoice_number: string | null
  invoice_date: string | null
  counterparty: string | null
  invoice_amount: number
  invoice_currency: string
  direction: 'sent' | 'received'
  bank_line_id: number
  bank_doc_id: number
  bank_filename: string
  bank_date: string | null
  bank_amount: number
  bank_currency: string
  bank_label: string | null
  confirm_amount: number | null
  confidence: 'likely' | 'possible'
  reason: string
}
/** What the documents add up to, for Home (docs/api.md). Amounts are those of the invoices you sent since `since`. */
export type Overview = {
  since: string
  /** One per currency, the one you invoice most in first. Never one mixed sum. */
  totals: { currency: string; invoiced: number; paid: number }[]
  /** Twelve months, oldest first, in the first currency: "2026-10". */
  months: { month: string; invoiced: number; paid: number }[]
  waiting: {
    id: number; document_id: number; occurred_at: string; amount_gross: number; remaining_amount: number; currency: string
    number: string | null; counterparty: number | null; counterparty_name: string | null
  }[]
  upcoming: (Fact & { who: number | null; who_name: string | null })[]
  /** False until a bank statement is read: nothing can be told paid from unpaid before. */
  statements: boolean
  missing: Missing[]
  changes_waiting: number
  suggested_matches?: SuggestedMatch[]
}
export type Removed = { correction_id: number; entity: { id: number; name: string } }

export type Correction = {
  id: number; kind: string; summary: string; evidence: string; status: 'active' | 'revoked' | 'conflict'
  created_at: string; conflict_code: string | null
}
export type Proposal = {
  id: number; kind: string; title: string; note: string | null
  links: { label: string; href: string }[]
  rows: { field: string; before: string; after: string }[]
}

/** An Excel file the chat made (classeur/exports.py), downloaded from /api/exports/{id}. */
export type ExportFile = {
  id: string; kind: 'expenses' | 'pnl' | 'statements' | 'custom' | 'zip'; filename: string; bytes: number | null; rows: number | null
  created_at: string; expires_at: string; documents: number
}

/** A chart or headline tiles the chat drew from SQL (classeur/charts.py). */
export type ChartUnit = 'money' | 'count' | 'number' | 'percent'
export type ChatChartSeries = { name: string; values: (number | null)[] }
export type ChatChartTile = { label: string; value: number | null; note: string | null; currency: string | null }
export type ChatChart =
  | {
      kind: 'bar' | 'line'
      title: string
      unit: ChartUnit
      currency: string | null
      stacked: boolean
      x: string[]
      series: ChatChartSeries[]
    }
  | {
      kind: 'tiles'
      title: string
      unit: ChartUnit
      tiles: ChatChartTile[]
    }

export type ChatEvent =
  | { type: 'step'; tool: string; document?: { id: number; filename: string } | null }
  | { type: 'proposal'; proposal: Proposal }
  | { type: 'file'; file: ExportFile }
  | { type: 'chart'; chart: ChatChart }
  | {
      type: 'answer'; text: string; cut: boolean; blank?: boolean; seconds: number
      cited_elements?: number[]; cited_documents?: number[]
      element_documents: Record<string, number>; document_names: Record<string, string>
    }
  | { type: 'error'; text: string }

export class ApiError extends Error {
  status: number
  errors: string[]
  requestId: string | null
  constructor(status: number, message: string, errors: string[] = [], requestId: string | null = null) {
    super(message)
    this.status = status
    this.errors = errors
    this.requestId = requestId
  }
}

/** The longest question the server takes (ChatRequest in classeur/app.py). */
export const QUESTION_MAX = 20000

const unreachableMessage = () => getCopy(getLang()).api.unreachable
const genericMessage = () => getCopy(getLang()).api.generic

// Set by the app: a 401 on any call means the session is gone, and the app shows the sign-in screen.
let signedOut = () => {}
export const onSignedOut = (fn: () => void) => { signedOut = fn }

async function send(method: string, path: string, body?: unknown, signal?: AbortSignal): Promise<Response> {
  const form = body instanceof FormData
  let res: Response
  try {
    res = await fetch(path, {
      method,
      signal,
      headers: body === undefined || form ? undefined : { 'content-type': 'application/json' },
      body: body === undefined ? undefined : form ? body : JSON.stringify(body),
    })
  } catch {
    throw unreachable(method, path, signal?.aborted)
  }
  return checked(res, method, path)
}

function unreachable(method: string, path: string, aborted?: boolean) {
  if (path !== '/api/chat' && path !== '/api/telemetry/browser' && !aborted) {
    window.dispatchEvent(new CustomEvent('classeur:api-error', {
      detail: { method, path, status: 0, message: unreachableMessage(), requestId: null },
    }))
  }
  return new ApiError(0, unreachableMessage())
}

// A tab stays open for days, and the app does not reload by itself: the server names its build on every answer, and
// once that name changes the next change of page loads the new app (NewBuild in App.tsx). Not while a file or an
// answer is still on its way, since a reload would cut it.
let build: string | null = null
let deployed = false
let sending = 0
export const newBuildWaiting = () => deployed && sending === 0
const whileSending = async <T>(work: Promise<T>): Promise<T> => {
  sending++
  try { return await work } finally { sending-- }
}

async function checked(res: Response, method: string, path: string): Promise<Response> {
  const named = res.headers.get('x-papertight-build')
  if (named) {
    build ??= named
    deployed ||= named !== build
  }
  if (res.status === 401 && path !== '/api/login') signedOut()
  if (!res.ok) {
    const data = await res.json().catch(() => ({}))
    const requestId = res.headers.get('x-request-id')
    // The server writes English: a sentence it is known to say is shown in the visitor's language.
    const message = typeof data.detail === 'string' && data.detail !== 'Not Found'
      ? (getCopy(getLang()).server[data.detail] ?? data.detail)
      : genericMessage()
    if (res.status >= 500 && path !== '/api/chat' && path !== '/api/telemetry/browser') {
      window.dispatchEvent(new CustomEvent('classeur:api-error', {
        detail: { method, path, status: res.status, message, requestId },
      }))
    }
    throw new ApiError(
      res.status,
      message,
      Array.isArray(data.errors) ? data.errors : [],
      requestId,
    )
  }
  return res
}

const call = async <T>(method: string, path: string, body?: unknown): Promise<T> => {
  const res = await send(method, path, body)
  return res.status === 204 ? (undefined as T) : res.json()
}

const langQuery = (lang?: Lang) => (lang ? `?lang=${lang}` : '')

export const api = {
  authConfig: () => call<AuthConfig>('GET', '/api/auth/config'),
  session: () => call<Session>('GET', '/api/session'),
  /** `next` is set when the person came from an AI app's authorization: sign-in goes back to it. */
  login: (email: string, password: string) => call<Session & { next?: string }>('POST', '/api/login', { email, password }),
  oauthRequest: (req: string) => call<OAuthRequest>('GET', `/api/oauth/requests/${encodeURIComponent(req)}`),
  approveOAuth: (req: string, write: boolean) => call<{ redirect: string }>('POST', `/api/oauth/requests/${encodeURIComponent(req)}/approve`, { write }),
  denyOAuth: (req: string) => call<{ redirect: string }>('POST', `/api/oauth/requests/${encodeURIComponent(req)}/deny`),
  listGrants: () => call<{ grants: Grant[] }>('GET', '/api/oauth/grants'),
  /** Write can only be switched off here; turning it on takes a new authorization from the app. */
  setGrantWrite: (id: number, write: boolean) => call<Grant>('PATCH', `/api/oauth/grants/${id}`, { write }),
  revokeGrant: (id: number) => call<void>('DELETE', `/api/oauth/grants/${id}`),
  logout: () => call<void>('POST', '/api/logout'),
  /** A person with a password confirms with it; one who came in with Google types their address back. */
  deleteAccount: (confirm: { password: string } | { email: string }) =>
    call<{ status: 'deleted'; scope: 'team' | 'user'; documents: number; files_deleted: number }>('POST', `/api/account/delete${langQuery(getLang())}`, confirm),
  firstVisitDone: () => call<Session>('POST', '/api/session/first-visit'),
  setWeeklyEmail: (on: boolean, every?: 'week' | 'month') => call<Session>('PUT', '/api/account/weekly-email', { on, every }),
  /** `reset` says the person already has a password: the link came from "Forgot your password?" or a new link. */
  invite: (token: string) => call<{ name: string; email: string; reset: boolean }>('GET', `/api/invite/${encodeURIComponent(token)}`),
  /** `name` is for someone invited from the waiting list, whose invite has none (`invite` answers name ""). */
  acceptInvite: (token: string, password: string, name?: string) => call<Session>('POST', `/api/invite/${encodeURIComponent(token)}`, { password, name }),
  /** The landing page's sign-up: the same answer whether the address is new or already has an account. */
  signUp: (email: string) => call<void>('POST', `/api/signup${langQuery(getLang())}`, { email }),
  /** "Forgot your password?": the same answer whether or not the address has an account. */
  forgotPassword: (email: string) => call<void>('POST', `/api/password/forgot${langQuery(getLang())}`, { email }),

  /** `source` says which offer was clicked, for the funnel. */
  createCheckout: (plan: 'essential' | 'pro' | 'founding', interval: BillingInterval, source: CheckoutSource = 'plan') =>
    call<{ url: string }>('POST', '/api/billing/checkout', { plan, interval, source }),
  usage: () => call<Usage>('GET', '/api/usage'),
  /** Signed out too: Founding seats left, `left` null when the plan is not offered. */
  founding: () => call<{ seats: number; left: number | null }>('GET', '/api/founding'),
  createBillingPortal: () => call<{ url: string }>('POST', '/api/billing/portal'),
  syncBilling: (checkout_id?: string | null) =>
    call<Session>('POST', '/api/billing/sync', checkout_id ? { checkout_id } : {}),

  /** The last files added, for Home: as many as its tallest window shows. */
  documents: () => call<DocList>('GET', '/api/documents?limit=8'),
  archive: (query: string) => call<ArchivePage>('GET', `/api/archive?${query}`),
  /** `onProgress` gets the share of the files sent so far, 0 to 1. XHR, not fetch: only XHR reports it. The store sends
   *  one file per call (sendEach in store.tsx). */
  upload: (files: File[], onProgress?: (sent: number) => void) => {
    const form = new FormData()
    files.forEach((f) => form.append('files', f))
    return whileSending(new Promise<Response>((resolve, reject) => {
      const xhr = new XMLHttpRequest()
      xhr.open('POST', '/api/documents')
      xhr.responseType = 'blob'
      xhr.upload.onprogress = (e) => { if (e.lengthComputable) onProgress?.(e.loaded / e.total) }
      xhr.onload = () => {
        const requestId = xhr.getResponseHeader('x-request-id')
        resolve(new Response(xhr.response, { status: xhr.status, headers: requestId ? { 'x-request-id': requestId } : {} }))
      }
      xhr.onerror = () => reject(unreachable('POST', '/api/documents'))
      xhr.send(form)
    }))
      .then((res) => checked(res, 'POST', '/api/documents'))
      .then((res) => res.json() as Promise<{ documents: { id: number; created: boolean; held: boolean }[] }>)
  },
  retry: (id: number) => call<unknown>('POST', `/api/documents/${id}/retry`),
  deleteDocument: (id: number) => call<{ status: 'deleted'; id: number; filename: string; documents: number }>('DELETE', `/api/documents/${id}`),
  document: (id: number, lang?: Lang) => call<DocDetail>('GET', `/api/documents/${id}${langQuery(lang)}`),

  identity: () => call<Identity>('GET', '/api/identity'),
  saveIdentity: (entities: Me[]) => call<Identity>('PUT', '/api/identity', { entities }),

  overview: (lang?: Lang) => call<Overview>('GET', `/api/overview${langQuery(lang)}`),
  dismissMissing: (series: MissingSeries, months: string[]) => call<{ ok: boolean }>('POST', '/api/missing/dismiss', { series, months }),
  endedMissing: (series: MissingSeries) => call<{ ok: boolean }>('POST', '/api/missing/ended', { series }),
  comingDone: (fact_key: string) => call<{ ok: boolean }>('POST', '/api/coming/done', { fact_key }),
  weeklyAction: (token: string) => call<{ do: string; what: string; used?: boolean }>('GET', `/api/w/${encodeURIComponent(token)}`),
  confirmWeeklyAction: (token: string) => call<{ status: 'done' | 'used' | 'gone' }>('POST', `/api/w/${encodeURIComponent(token)}`),

  entities: () => call<{ entities: EntityRow[] }>('GET', '/api/entities'),
  entity: (id: number, lang?: Lang) => call<EntityDetail>('GET', `/api/entities/${id}${langQuery(lang)}`),
  payments: (invoice: number) => call<InvoicePayments>('GET', `/api/records/${invoice}/payments`),
  paymentCandidates: (invoice: number, q: string, offset: number) =>
    call<{ lines: PaymentLine[]; has_more: boolean }>('GET', `/api/records/${invoice}/payment-candidates?${new URLSearchParams({ q, offset: String(offset) })}`),
  /** `amount` in the invoice's currency, or null for "this line settles what is left". */
  confirmPayment: (invoice: number, bank_line_id: number, amount: string | null) =>
    call<InvoicePayments>('POST', `/api/records/${invoice}/payments`, amount === null ? { bank_line_id, settle_balance: true } : { bank_line_id, amount }),
  dismissPaymentSuggestion: (key: string) =>
    call<{ ok: boolean }>('POST', '/api/payments/suggestions/dismiss', { key }),
  undoPayment: (invoice: number, confirmation: number) =>
    call<InvoicePayments>('DELETE', `/api/records/${invoice}/payments/${confirmation}`),
  removeEntity: (id: number) => call<Removed>('DELETE', `/api/entities/${id}`),

  exports: () => call<{ files: ExportFile[]; left: number | null }>('GET', '/api/exports'),

  corrections: () => call<{ entries: Correction[]; from_email: Proposal[] }>('GET', '/api/corrections'),
  apply: (proposal: number) => call<{ correction_id: number }>('POST', `/api/corrections/proposals/${proposal}/apply`),
  dismiss: (proposal: number) => call<unknown>('POST', `/api/corrections/proposals/${proposal}/dismiss`),
  undo: (correction: number) => call<{ conflicts: number }>('POST', `/api/corrections/${correction}/undo`),
}

export async function reportChatFeedback({
  requestId,
  conversationId,
  note,
}: {
  requestId?: string | null
  conversationId?: string
  note?: string
}): Promise<void> {
  await send('POST', '/api/telemetry/browser', {
    kind: 'chat_feedback',
    page: location.pathname,
    message: (note?.trim() || 'Tester flagged this answer as wrong.').slice(0, 2000),
    related_request_id: requestId ?? undefined,
    conversation_id: conversationId,
  })
}

/** A source opened from an answer: whether people check the proof. Lost quietly if the server does not take it. */
export function reportCitation(turn: { requestId?: string | null; conversationId?: string }, document: number, where: 'inline' | 'card' | 'panel'): void {
  send('POST', '/api/telemetry/browser', {
    kind: 'citation_opened',
    page: location.pathname,
    related_request_id: turn.requestId ?? undefined,
    conversation_id: turn.conversationId,
    details: { document_id: document, where },
  }).catch(() => {})
}

/** The chat's stream: one JSON object per line, as they arrive. */
export async function* ask(
  question: string,
  history: { question: string; answer: string }[],
  { conversationId, signal, onRequestId }: { conversationId?: string; signal?: AbortSignal; onRequestId?: (id: string | null) => void } = {},
): AsyncGenerator<ChatEvent> {
  let requestId: string | null = null
  let reader: ReadableStreamDefaultReader<Uint8Array> | undefined
  sending++
  try {
    const res = await send('POST', '/api/chat', { question, history, conversation_id: conversationId }, signal)
    requestId = res.headers.get('x-request-id')
    onRequestId?.(requestId)
    reader = res.body!.getReader()
    const decoder = new TextDecoder()
    let rest = ''
    let terminal = false
    for (;;) {
      const { done, value } = await reader.read()
      rest += decoder.decode(value, { stream: !done })
      const lines = rest.split('\n')
      rest = done ? '' : lines.pop()!
      for (const line of lines) {
        if (!line.trim()) continue
        const event: ChatEvent = JSON.parse(line)
        if (!['step', 'proposal', 'file', 'chart', 'answer', 'error'].includes(event?.type))
          throw new Error('The chat stream contained an invalid event.')
        terminal ||= event.type === 'answer' || event.type === 'error'
        yield event
      }
      if (done) break
    }
    if (!terminal) throw new Error('The chat stream ended before an answer arrived.')
  } catch (error) {
    if (!signal?.aborted) {
      // The reporter is loaded by the server when demo capture is enabled.
      window.dispatchEvent(new CustomEvent('classeur:chat-error', {
        detail: { error, conversationId, requestId: requestId ?? (error instanceof ApiError ? error.requestId : null) },
      }))
    }
    throw error
  } finally {
    sending--
    reader?.releaseLock()
  }
}
