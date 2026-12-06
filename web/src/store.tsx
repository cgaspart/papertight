// What the screens share: who is signed in, the list of documents, and the conversation (so it survives a visit to a
// cited document and back).
import { createContext, useCallback, useContext, useEffect, useRef, useState, type ReactNode } from 'react'

import { toast } from './components/ui/toast'
import { ApiError, api, ask, reportChatFeedback, type ChatChart, type ChatEvent, type DocList, type ExportFile, type Overview, type Proposal, type Usage } from './lib/api'
import { getCopy, useI18n } from './lib/i18n'
import { getLang } from './lib/lang'
import { day } from './lib/words'
import { SessionProvider, useSession } from './session'

export { SessionProvider, useSession }

export type Card = { proposal: Proposal; outcome?: 'applied' | 'dismissed' | 'undone'; correctionId?: number }
export type Turn = {
  id: number
  question: string
  step?: Extract<ChatEvent, { type: 'step' }>
  answer?: Extract<ChatEvent, { type: 'answer' }>
  failed?: boolean
  /** The month's questions were used up: the turn shows the offer instead of an answer. */
  limited?: boolean
  requestId?: string | null
  conversationId?: string
  flagged?: boolean
  cards: Card[]
  /** Charts and headline tiles drawn while answering. */
  charts: ChatChart[]
  /** Excel files made while answering. */
  files: ExportFile[]
}

/** The files being added, for the tray: `sent` is the share sent so far, 0 to 1. `result` is said once they are in. */
export type Upload = {
  id: number
  files: File[]
  sent: number
  state: 'sending' | 'done' | 'failed'
  result?: { title: string; description?: string }
}

type Store = {
  list: DocList | null
  /** Why the list could not be loaded, as a sentence. */
  listError: string | null
  reload: () => Promise<void>
  /** What the documents add up to, for Home. Undefined until it has come; Home does without it if it never does. */
  refreshOverview: () => void
  overview: Overview | undefined
  /** This month against the plan; null until it has come. */
  usage: Usage | null
  addFiles: (files: FileList | null) => void
  upload: Upload | null
  /** Documents the last upload created, so the list can mark them as they arrive. */
  fresh: number[]
  tryAgain: (id: number) => void
  /** Deletes a document for good, says so, and refreshes the list. False when it could not. */
  remove: (doc: { id: number; filename: string }) => Promise<boolean>
  turns: Turn[]
  busy: boolean
  send: (question: string) => void
  /** Asks a failed turn's question again, in its place. */
  askAgain: (turn: Turn) => void
  flagTurn: (turn: Turn, note?: string) => Promise<void>
  settle: (turn: number, proposal: number, change: Partial<Card>) => void
  startOver: () => void
}
const StoreContext = createContext<Store | null>(null)
export const useStore = () => useContext(StoreContext)!

const say = (e: unknown) => toast.error(e instanceof ApiError ? e.message : getCopy(getLang()).api.generic)

// What a slow line or a dropped connection looks like: no answer at all, or the proxy's own error page.
const CUT = new Set([0, 502, 503, 504])
const pause = (ms: number) => new Promise((done) => setTimeout(done, ms))

/** One file per request, one after the other: the proxy cuts a request it has not finished reading in time (Traefik's
 *  read timeout), so a slow line loses at most the file being sent, and only that file is sent again. A cut is tried twice more; any other refusal
 *  (signed out, over the plan) stops the rest and is said once. `onProgress` gets the share of all the bytes sent. */
async function sendEach(files: File[], onProgress: (sent: number) => void) {
  const total = files.reduce((n, f) => n + f.size, 0) || 1
  const documents: { id: number; created: boolean; held: boolean }[] = []
  const cut: string[] = []
  const arrived: File[] = []
  let before = 0
  for (const file of files) {
    for (let attempt = 1; ; attempt++) {
      try {
        documents.push(...(await api.upload([file], (sent) => onProgress((before + sent * file.size) / total))).documents)
        arrived.push(file)
        break
      } catch (e) {
        if (!(e instanceof ApiError && CUT.has(e.status))) return { documents, arrived, cut, refused: e }
        if (attempt === 3) { cut.push(file.name); break }
        await pause(2000 * attempt)
      }
    }
    before += file.size
  }
  return { documents, arrived, cut, refused: null as unknown }
}

/** Mounted only while someone is signed in, so nothing of one person's stays for the next. */
export function StoreProvider({ children }: { children: ReactNode }) {
  const { lang } = useI18n()
  const [list, setList] = useState<DocList | null>(null)
  const [listError, setListError] = useState<string | null>(null)
  const [turns, setTurns] = useState<Turn[]>([])
  const [busy, setBusy] = useState(false)
  const [upload, setUpload] = useState<Upload | null>(null)
  const [fresh, setFresh] = useState<number[]>([])
  const [overview, setOverview] = useState<Overview>()
  const [usage, setUsage] = useState<Usage | null>(null)
  const [asked, setAsked] = useState(0)
  const conversation = useRef<string | undefined>(undefined)

  const reload = useCallback(
    () => api.documents().then((l) => { setList(l); setListError(null) }, (e: ApiError) => setListError(e.message)),
    [],
  )
  useEffect(() => { void reload() }, [reload])
  // Asked for at once, beside the list, then again each time one more document is read or one is deleted: that is
  // when the sums can change. ponytail: a correction that changes an amount shows here at the next of those.
  const read = list?.read
  const [overviewRevision, setOverviewRevision] = useState(0)
  const refreshOverview = () => setOverviewRevision(n => n + 1)
  useEffect(() => {
    let current = true
    api.overview(lang).then(value => { if (current) setOverview(value) }, () => {})
    return () => { current = false }
  }, [read, overviewRevision, lang])
  // Asked again when the list changes (a file added, read, deleted or let through), after each question and when the
  // plan changes (back from the checkout).
  const plan = useSession().session?.billing?.plan
  useEffect(() => { api.usage().then(setUsage, () => {}) }, [list?.total, list?.read, list?.busy, asked, plan])
  // While files wait over the cap, the list is asked for every 30 seconds: the server lets them through on the 1st or
  // after an upgrade, and they then show as being read.
  useEffect(() => {
    if (!usage?.held) return
    const timer = setInterval(reload, 30000)
    return () => clearInterval(timer)
  }, [usage?.held, reload])
  // While a file is being read the list is asked for again every 3 seconds, as the server's `busy` says.
  useEffect(() => {
    if (!list?.busy) return
    const timer = setInterval(reload, 3000)
    return () => clearInterval(timer)
  }, [list?.busy, reload])

  const addFiles = (picked: FileList | null) => {
    const all = [...(picked ?? [])] // copied now: the input is emptied right after
    // A file still downloading or syncing (a cloud folder, a scan just shared) can reach the browser with 0 bytes.
    const empty = all.filter((f) => f.size === 0).map((f) => f.name)
    if (empty.length) toast.error(getCopy(getLang()).upload.empty(empty), { description: getCopy(getLang()).upload.emptyWhy })
    const files = all.filter((f) => f.size > 0)
    if (!files.length) return
    const id = Date.now()
    // ponytail: one tray. A second upload while one runs takes it over; the first still lands in the list.
    const set = (change: Partial<Upload>) => setUpload((u) => (u?.id === id ? { ...u, ...change } : u))
    setUpload({ id, files, sent: 0, state: 'sending' })
    void sendEach(files, (sent) => set({ sent })).then(({ documents, arrived, cut, refused }) => {
      const words = getCopy(getLang()).upload
      if (cut.length) toast.error(words.cut(cut), { description: words.cutWhy })
      if (refused) say(refused)
      if (!documents.length) { set({ state: 'failed' }); return }
      const created = documents.filter((d) => d.created).map((d) => d.id)
      const known = documents.length - created.length
      const held = documents.filter((d) => d.created && d.held).length
      const plan = getCopy(getLang()).plan
      set({
        files: arrived, // the tray names only what arrived; the toast names the rest
        sent: 1,
        state: 'done',
        result: held
          ? { title: plan.heldAdded(held), description: plan.heldAddedWhy(day(usage?.resets_at, getLang())) }
          : !created.length
            ? { title: words.already, description: known === 1 ? words.alreadyOne : words.alreadyMany }
            : { title: words.added(created.length), description: known ? (known === 1 ? words.wasHere : words.wereHere(known)) : undefined },
      })
      setFresh(created)
      return reload()
    }).finally(() => setTimeout(() => setUpload((u) => (u?.id === id ? null : u)), 2600))
  }
  const tryAgain = (id: number) => void api.retry(id).then(reload, say)
  // For good: the file, what was found inside it, and everything papertight learned from them. There is no undo.
  const remove = (doc: { id: number; filename: string }) => api.deleteDocument(doc.id).then(({ documents }) => {
    const words = getCopy(getLang()).docs
    toast.success(words.deleted(doc.filename), { description: documents > 1 ? words.deletedMany : words.deletedOne })
    void reload()
    return true
  }, (e) => { say(e); return false })

  const patch = (id: number, change: (turn: Turn) => Partial<Turn>) =>
    setTurns((all) => all.map((t) => (t.id === id ? { ...t, ...change(t) } : t)))

  const run = async (question: string, earlier: Turn[]) => {
    const id = Date.now()
    conversation.current ??= globalThis.crypto?.randomUUID?.()
    const conversationId = conversation.current
    setTurns([...earlier, { id, question, conversationId, cards: [], charts: [], files: [] }])
    setBusy(true)
    let ended = false
    try {
      const history = earlier.flatMap((t) => (t.answer ? [{ question: t.question, answer: t.answer.text }] : []))
      for await (const event of ask(question, history, {
        conversationId,
        onRequestId: (requestId) => patch(id, () => ({ requestId })),
      })) {
        if (event.type === 'step') patch(id, () => ({ step: event }))
        else if (event.type === 'proposal') patch(id, (t) => ({ cards: [...t.cards, { proposal: event.proposal }] }))
        else if (event.type === 'chart') patch(id, (t) => ({ charts: [...t.charts, event.chart] }))
        else if (event.type === 'file') patch(id, (t) => ({ files: [...t.files, event.file] }))
        else {
          ended = true
          patch(id, () => (event.type === 'answer' && !event.blank ? { answer: event } : { failed: true }))
        }
      }
    } catch (e) {
      // The month's questions are used up: the turn offers the plan. Otherwise the connection dropped, or the server
      // refused: shown as a failed turn, with a way to ask again.
      if (e instanceof ApiError && e.status === 402) {
        ended = true
        patch(id, () => ({ limited: true }))
      }
    }
    if (!ended) patch(id, () => ({ failed: true }))
    setBusy(false)
    setAsked((n) => n + 1)
  }
  const send = (question: string) => { if (!busy && question.trim()) void run(question.trim(), turns) }
  const askAgain = (turn: Turn) => { if (!busy) void run(turn.question, turns.filter((t) => t !== turn)) }
  const flagTurn = async (turn: Turn, note?: string) => {
    await reportChatFeedback({ requestId: turn.requestId, conversationId: turn.conversationId, note })
    patch(turn.id, () => ({ flagged: true }))
    toast.info(getCopy(getLang()).upload.flagged)
  }
  const startOver = () => {
    conversation.current = undefined
    setTurns([])
  }
  const settle = (turn: number, proposal: number, change: Partial<Card>) =>
    patch(turn, (t) => ({ cards: t.cards.map((c) => (c.proposal.id === proposal ? { ...c, ...change } : c)) }))

  return (
    <StoreContext.Provider value={{ list, listError, reload, overview, refreshOverview, usage, addFiles, upload, fresh, tryAgain, remove, turns, busy, send, askAgain, flagTurn, settle, startOver }}>
      {children}
    </StoreContext.Provider>
  )
}
