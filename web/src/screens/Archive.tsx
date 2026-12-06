import { ArrowUpRight, Folder as FolderIcon } from 'lucide-react'
import { useRef, type ReactNode } from 'react'
import { Link, useLocation, useSearchParams } from 'react-router'

import { HeldNotice } from '@/components/Plan'
import { DeleteButton } from '@/components/ui/delete-button'
import { Folder } from '@/components/ui/folder-component'
import { toast } from '@/components/ui/toast'
import { api, type ArchiveDoc } from '@/lib/api'
import { useI18n } from '@/lib/i18n'
import { cn } from '@/lib/utils'
import { FOLDERS } from '@/lib/words'
import { useStore } from '@/store'

import { DownloadLink, Paper, shows, WhatWasRead } from './Documents'
import { SearchField, When } from './find'
import { MailIn } from './mailin'
import { AddFiles, DocList, Title, Trouble, UploadNotice, useLoad, useMedia } from './parts'

type LinkState = { archiveSearch: string; previous: string[] }

/** The file picked in the list, beside it: what was read in it and the paper itself. Its own screen has the rest
 *  (payments, bank lines, every piece of text). In a narrow pane what was read comes first and the paper takes the
 *  height left; in a wide one (34rem: the pane of a 1440px window, beside a folders pane of 13rem or a little more in
 *  French) they stand side by side. */
function Preview({ doc, linkState }: { doc: ArchiveDoc; linkState: LinkState }) {
  const { lang, t } = useI18n()
  const { list, reload: reloadList, remove } = useStore()
  // Asked for again whenever the list moves on: a file being read shows its next step here too.
  const { data, error, reload } = useLoad(() => api.document(doc.id, lang), [doc.id, lang, list])
  // The last file stays, dimmed and out of reach, while the next one is on its way: nothing blinks between two presses,
  // and nothing of the last file (its retry, its links) can be pressed for the next one.
  const waiting = data?.document.id !== doc.id
  const tryAgain = () => void api.retry(doc.id).then(() => { reload(); void reloadList() }, (e: Error) => toast.error(e.message))
  // A file the browser cannot show has no paper here: what was read takes the whole pane, the download its heading.
  const paper = !!data && shows(data.document)
  return (
    <section aria-label={doc.filename} aria-busy={waiting && !error} className="glass @container flex min-h-0 min-w-0 flex-col p-4">
      <header className="flex items-start justify-between gap-3 px-1 pb-3">
        <h2 className="min-w-0 break-words pt-1.5 text-lg font-medium leading-snug">{doc.filename}</h2>
        <span className="flex shrink-0 items-center gap-1.5">
          {/* Only once this file is known: until then whether it can be shown is the last file's answer. */}
          {data && !waiting && !paper && <DownloadLink id={doc.id} brief />}
          {/* The way to the file's own screen is the pane's one action: on sky, so it is seen on the white glass. */}
          <Link to={`/documents/${doc.id}`} state={{ ...linkState, filename: doc.filename }}
            className="btn-quiet !gap-1 !border-sky/70 !bg-sky/30 !py-1.5 !pl-4 !pr-3 text-sm !font-semibold hover:!bg-sky/45">{t.docs.openDoc}<ArrowUpRight aria-hidden className="size-4" strokeWidth={2.2} /></Link>
          {/* One bin per file: picking another file closes one left open, so its Delete never lands on the next. */}
          <DeleteButton key={doc.id} aria-label={t.docs.delete(doc.filename)} onConfirm={() => void remove(doc)} />
        </span>
      </header>
      {error && !data ? (
        <Trouble onRetry={reload}>{error}</Trouble>
      ) : !data ? (
        <p role="status" className="late px-1 text-soft">{t.common.opening}</p>
      ) : (
        <div inert={waiting} className={cn('flex min-h-0 flex-1 flex-col gap-4 overflow-y-auto transition-opacity duration-200', paper && '@[34rem]:grid @[34rem]:grid-cols-[minmax(0,1fr)_15rem] @[34rem]:overflow-visible @[52rem]:grid-cols-[minmax(0,1fr)_18rem]', waiting && 'opacity-60')}>
          <div className={cn('min-w-0 shrink-0 px-1', paper && '@[34rem]:overflow-y-auto')}>
            <WhatWasRead data={data} onRetry={tryAgain} />
          </div>
          {paper && <div className="min-h-[16rem] flex-1 @[34rem]:order-first @[34rem]:min-h-0"><Paper doc={data.document} fill glance /></div>}
        </div>
      )}
    </section>
  )
}

/** A folder's line in the pane of folders: the one in force stands out in white. */
const shelf = (on: boolean) => cn('flex w-full cursor-pointer items-center gap-2 rounded-xl px-2 py-2 text-left', on ? 'bg-white/80 font-medium shadow-[inset_0_1px_0_white]' : 'hover:bg-white/45')

export function Documents() {
  const { lang, t } = useI18n()
  const { list } = useStore()
  const location = useLocation()
  const [params, setParams] = useSearchParams()
  const folder = FOLDERS.find((name) => name === params.get('folder'))
  const year = params.get('year') ?? ''
  const month = params.get('month') ?? ''
  const q = params.get('q') ?? ''
  const cursor = params.get('cursor') ?? ''
  const previous: string[] = location.state?.previous ?? []
  // On a computer the list has the folders on one side and the file picked on the other: `open` says which file.
  // It is not part of what the server is asked for.
  const panes = useMedia('(min-width: 80rem)')
  const asked = new URLSearchParams(params)
  asked.delete('open')
  const query = asked.toString()
  const results = useRef<HTMLDivElement>(null)
  const { data, error, reload } = useLoad(async () => ({ query, page: await api.archive(query) }), [query, list])
  // The last page that came stays on screen, dimmed, while the next is on its way: nothing blinks between two keys.
  const page = data?.page
  const waiting = data?.query !== query
  const filtered = Boolean(q || folder || year)
  const empty = q ? t.docs.noSearchMatches : filtered || cursor ? t.docs.noMatches : t.docs.empty
  // What the list holds, said in its title: "Invoices, October 2026", or "Results for “cable”, Invoices".
  const period = !year ? '' : !month ? year
    : new Intl.DateTimeFormat(lang, { month: 'long', year: 'numeric', timeZone: 'UTC' }).format(Date.UTC(Number(year), Number(month) - 1))
  const linkState = { archiveSearch: location.search, previous }
  // Beside the list: the file picked, or the first of the list until one is.
  const shown = page?.documents.find((doc) => doc.id === Number(params.get('open'))) ?? page?.documents[0]

  function update(changes: Record<string, string>, history: string[] = [], replace = false) {
    const next = new URLSearchParams(params)
    next.delete('cursor')
    next.delete('open')
    for (const [key, value] of Object.entries(changes)) {
      if (value) next.set(key, value)
      else next.delete(key)
    }
    setParams(next, { state: { previous: history }, replace })
    if ('cursor' in changes) {
      results.current?.focus({ preventScroll: true })
      results.current?.scrollIntoView({ block: 'start' })
    }
  }
  // Picking a file is not a step to come back from: Back leaves the screen, as it did before the press.
  function pick(id: number) {
    const next = new URLSearchParams(params)
    next.set('open', String(id))
    setParams(next, { state: location.state, replace: true })
  }

  const clear = () => update({ folder: '', q: '', year: '', month: '' })
  const pickFolder = (name: string) => update({ folder: folder === name ? '' : name, year: '', month: '' })
  const folders = FOLDERS.filter((name) => page?.folders[name] || name === folder)
  // Typing replaces the address, so Back leaves the screen in one step, not letter by letter.
  const search = (
    <SearchField value={q} label={t.docs.searchFiles} slash onSearch={(next) => update({ q: next }, [], true)}
      aside={<When periods={page?.periods ?? []} year={year} month={month} onPick={(y, m) => update({ year: y, month: m })} />} />
  )
  const title = [q ? t.docs.found(q) : !folder && t.docs.all, folder && t.folders[folder], period].filter(Boolean).join(', ')
  const count = page && (
    <span className="flex flex-wrap items-baseline justify-end gap-x-3 text-sm text-soft">
      <span aria-live="polite">{t.docs.files(page.total)}</span>
      {filtered && <button type="button" className="cursor-pointer underline underline-offset-2" onClick={clear}>{t.docs.clearFilters}</button>}
    </span>
  )
  const pages = (cursor || page?.next_cursor) && (
    <div className="flex justify-between gap-3">
      {cursor && <button type="button" className="btn-quiet"
        onClick={() => update({ cursor: previous.at(-1) ?? '' }, previous.slice(0, -1))}>
        {previous.length ? t.docs.previousPage : t.docs.firstPage}
      </button>}
      {page?.next_cursor && <button type="button" className="btn-quiet ml-auto"
        onClick={() => update({ cursor: page.next_cursor! }, [...previous, cursor])}>{t.docs.nextPage}</button>}
    </div>
  )
  const files = (pane: boolean): ReactNode => (
    <>
      {error && <Trouble onRetry={reload}>{error}</Trouble>}
      {!error && !page && <p role="status" className={cn('late text-soft', pane ? 'py-4' : 'glass p-5')}>{t.common.loadingDocs}</p>}
      {!error && page && (
        <DocList key={data!.query} title={title} docs={page.documents} linkState={linkState} marked={q} action={count} empty={empty}
          {...(pane ? { picked: shown?.id, onPick: pick } : {})} />
      )}
    </>
  )

  // Nothing to list, and the panes would stand empty: one message across them, with the one way on from here.
  const nothing = page?.documents.length === 0
  const firstFiles = nothing && !filtered && !cursor

  // A computer: one window high, three panes side by side, each scrolling on its own, as in a mail app.
  if (panes)
    return (
      <div className="flex h-[calc(100dvh-4rem)] min-h-[30rem] flex-col gap-4">
        {/* Before the first file the lime button is in the middle of the screen, so the title does without it. */}
        <Title aside={firstFiles ? undefined : <AddFiles />}>{t.docs.title}</Title>
        <MailIn />
        <HeldNotice />
        {search}
        {nothing ? (
          <div className="glass grid min-h-0 flex-1 place-content-center justify-items-center gap-4 p-8 text-center">
            <p className="max-w-[44ch] text-soft">{firstFiles ? t.docs.none : empty}</p>
            {firstFiles ? <AddFiles /> : <button type="button" className="btn-quiet text-sm" onClick={clear}>{t.docs.clearFilters}</button>}
          </div>
        ) : (
        <div className="grid min-h-0 flex-1 grid-cols-[minmax(13rem,max-content)_minmax(17rem,0.75fr)_minmax(0,1.4fr)] gap-4">
          {/* 13rem, or as wide as its longest name needs: "Tous les documents" and its count do not fit in 13rem. */}
          <nav aria-label={t.docs.title} className="glass sky grid grid-cols-1 content-start gap-0.5 overflow-y-auto p-2">
            <button type="button" aria-pressed={!folder} onClick={() => update({ folder: '', year: '', month: '' })} className={shelf(!folder)}>
              <FolderIcon aria-hidden className="size-5 shrink-0 fill-sky/40 text-sky" strokeWidth={1.6} />
              <span className="min-w-0 flex-1 truncate">{t.docs.all}</span>
              {!folder && page && <span className="text-[13px] tabular-nums text-soft">{page.total}</span>}
            </button>
            {folders.map((name) => (
              <button key={name} type="button" aria-pressed={folder === name} onClick={() => pickFolder(name)} className={shelf(folder === name)}>
                <FolderIcon aria-hidden className="size-5 shrink-0 fill-sky/40 text-sky" strokeWidth={1.6} />
                <span className="min-w-0 flex-1 truncate">{t.folders[name]}</span>
                <span className="text-[13px] tabular-nums text-soft">{page?.folders[name] ?? 0}</span>
              </button>
            ))}
          </nav>
          <div ref={results} tabIndex={-1} aria-busy={!error && waiting}
            className={cn('glass grid min-h-0 min-w-0 content-start gap-3 overflow-y-auto px-4 pb-3 pt-1 transition-opacity duration-200', page && waiting && 'opacity-60')}>
            <div>{files(true)}</div>
            {pages}
          </div>
          {shown && <Preview doc={shown} linkState={linkState} />}
        </div>
        )}
        <UploadNotice className="text-center" />
      </div>
    )

  return (
    <div className="grid gap-5">
      <Title aside={<AddFiles />}>{t.docs.title}</Title>
      <MailIn />
      <HeldNotice />
      <UploadNotice className="-mt-3" />

      {search}

      <div className="-mx-1 -mb-5 flex gap-3 overflow-x-auto px-1 pb-7 empty:hidden">
        {folders.map((name) => (
          <button key={name} type="button" aria-pressed={folder === name} onClick={() => pickFolder(name)}
            className={cn('glass grid min-w-[9rem] max-w-72 flex-1 shrink-0 cursor-pointer justify-items-center px-3 pb-3 pt-5 text-center', folder === name && 'sky')}>
            <Folder size="xs" color="blue" />
            <span className="mt-1 font-medium">{t.folders[name]}</span>
            <span className="text-[13px] text-soft">{t.docs.files(page?.folders[name] ?? 0)}</span>
          </button>
        ))}
      </div>

      <div ref={results} tabIndex={-1} aria-busy={!error && waiting} className={cn('scroll-mt-4 transition-opacity duration-200', page && waiting && 'opacity-60')}>
        {files(false)}
      </div>
      {pages}
    </div>
  )
}
