import { useState } from 'react'
import { Link } from 'react-router'

import { toast } from '@/components/ui/toast'
import { api, type Correction, type Proposal } from '@/lib/api'
import { useI18n } from '@/lib/i18n'
import { correctionSummary, day, fieldLabel, fieldValue, proposalLinkLabel, proposalNote, proposalTitle } from '@/lib/words'
import { useStore } from '@/store'

import { Back, Title, Trouble, useLoad } from './parts'

/** The server's technical summary, cut down to what a person can read: no internal key, plain field names. */
function Entry({ entry, onUndo }: { entry: Correction; onUndo: () => void }) {
  const { lang, t } = useI18n()
  const evidence = entry.evidence === 'Removed on Companies & people' ? t.corrections.removedOnPeople : entry.evidence
  const summary = correctionSummary(entry.summary, t, lang)
  const noLonger = t.corrections
  return (
    <li className="grid grid-cols-[minmax(0,1fr)_auto] items-start gap-x-4 gap-y-1 border-t border-edge py-3 first:border-0">
      <span className="min-w-0">
        <span className="block break-words font-medium">{evidence || summary}</span>
        <span className="block break-words text-[13px] text-soft">{evidence && `${summary}, `}{day(entry.created_at, lang)}</span>
        {entry.status === 'conflict' && <span className="mt-1 block text-sm text-wait">{noLonger[entry.conflict_code as 'prior_mismatch'] ?? noLonger.prior_mismatch}</span>}
      </span>
      {entry.status === 'revoked'
        ? <span className="text-[13px] font-medium text-soft">{t.common.undone}</span>
        : <button type="button" className="btn-quiet !py-1 text-sm" onClick={onUndo}>{t.common.undo}</button>}
    </li>
  )
}

/** Pending proposal originating from an unverified reply to the weekly email, with Apply and Dismiss buttons. */
function EmailProposal({ proposal, onSettled }: { proposal: Proposal; onSettled: () => void }) {
  const { lang, t } = useI18n()
  const [busy, setBusy] = useState<'apply' | 'dismiss' | null>(null)
  const note = proposalNote(proposal, t)

  const act = (which: 'apply' | 'dismiss', req: Promise<unknown>, okMsg: string) => {
    if (busy) return
    setBusy(which)
    req.then(
      () => { toast.success(okMsg); onSettled() },
      (e: Error) => toast.error(e.message),
    ).finally(() => setBusy(null))
  }

  return (
    <li className="grid gap-2 border-t border-edge py-3.5 first:border-0">
      <p className="font-medium">{proposalTitle(proposal, t)}</p>
      {proposal.rows.length > 0 && (
        <dl className="grid gap-1 text-sm">
          {proposal.rows.map((r, idx) => (
            <div key={`${r.field}-${idx}`} className="flex flex-wrap gap-x-2 text-[13px]">
              <dt className="text-soft">{fieldLabel(r.field, t)}:</dt>
              <dd className="min-w-0 break-words">
                {r.before !== '-' && <span className="mr-1.5 text-soft line-through">{fieldValue(r.field, r.before, lang)}</span>}
                <span className="font-medium">{fieldValue(r.field, r.after, lang)}</span>
              </dd>
            </div>
          ))}
        </dl>
      )}
      {note && <p className="text-[13px] text-soft">{note}</p>}
      {proposal.links.length > 0 && (
        <p className="flex flex-wrap gap-x-3 gap-y-1 text-sm">
          {proposal.links.map((link) => (
            <Link key={link.href} to={link.href} className="underline underline-offset-2">{proposalLinkLabel(link.label, t)}</Link>
          ))}
        </p>
      )}
      <div className="mt-1 flex gap-2">
        <button
          type="button"
          className="btn-lime !py-1.5 text-sm"
          disabled={busy !== null}
          aria-busy={busy === 'apply'}
          onClick={() => act('apply', api.apply(proposal.id), t.chat.appliedToast)}
        >
          <span className="relative">{t.chat.apply}</span>
        </button>
        <button
          type="button"
          className="btn-quiet !py-1.5 text-sm"
          disabled={busy !== null}
          onClick={() => act('dismiss', api.dismiss(proposal.id), t.chat.dismissed)}
        >
          {t.chat.dismiss}
        </button>
      </div>
    </li>
  )
}

/** What the team corrected, with Undo, and the corrections that no longer fit. Reached from Chat and from Who I am. */
export function Corrections() {
  const { t } = useI18n()
  const { refreshOverview, reload: reloadList } = useStore()
  const { data, error, reload } = useLoad(api.corrections, [])
  const refreshAll = () => {
    reload()
    refreshOverview()
    void reloadList()
  }
  const undo = (entry: Correction) =>
    void api.undo(entry.id).then(() => {
      toast.success(t.common.undone)
      refreshAll()
    }, (e: Error) => toast.error(e.message))

  if (error && !data) return <Trouble onRetry={reload}>{error}</Trouble>
  const entries = data?.entries ?? []
  const fromEmail = data?.from_email ?? []
  const stale = entries.filter((e) => e.status === 'conflict')
  const rest = entries.filter((e) => e.status !== 'conflict')
  const list = (title: string, items: Correction[]) => (
    <section className="glass px-5 pb-1 pt-4">
      <h2 className="font-semibold">{title}</h2>
      <ul className="mt-1">{items.map((entry) => <Entry key={entry.id} entry={entry} onUndo={() => undo(entry)} />)}</ul>
    </section>
  )

  return (
    <div className="grid max-w-[46rem] gap-5">
      {/* Corrections are part of Chat (its link stays lit in the side bar here), so the way back leads there. */}
      <div className="-mb-4 px-1"><Back to="/chat">{t.chat.title}</Back></div>
      <Title>{t.corrections.title}</Title>
      <p className="-mt-2 max-w-[56ch] px-1 text-soft">{t.corrections.lead}</p>
      {data && entries.length === 0 && fromEmail.length === 0 && (
        <p className="glass p-6 text-center text-soft">{t.corrections.empty}</p>
      )}
      {fromEmail.length > 0 && (
        <section className="glass px-5 pb-1 pt-4">
          <h2 className="font-semibold">{t.corrections.fromEmail}</h2>
          <p className="mt-0.5 text-[13px] text-soft">{t.corrections.fromEmailNote}</p>
          <ul className="mt-1">
            {fromEmail.map((proposal) => (
              <EmailProposal key={proposal.id} proposal={proposal} onSettled={refreshAll} />
            ))}
          </ul>
        </section>
      )}
      {stale.length > 0 && list(t.corrections.stale, stale)}
      {rest.length > 0 && list(stale.length ? t.corrections.others : t.corrections.yours, rest)}
    </div>
  )
}
