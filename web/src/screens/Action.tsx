import { Check } from 'lucide-react'
import { useState } from 'react'
import { Link, useParams } from 'react-router'

import FluidOrb from '@/components/ui/fluid-orb'
import { ApiError, api } from '@/lib/api'
import { LangSwitch, useI18n } from '@/lib/i18n'
import { usePageMeta } from '@/lib/meta'

import { Credit, LegalLinks, useLoad } from './parts'

/** Confirm page for one-use action links sent in weekly and nudge emails (/w/:token). Never acts on GET; requires a button press. */
export function Action() {
  const { t } = useI18n()
  usePageMeta({ title: t.action.title, noindex: true })
  const { token } = useParams()
  const info = useLoad(() => api.weeklyAction(token!), [token])
  const [status, setStatus] = useState<'done' | 'used' | 'gone' | null>(null)
  const [busy, setBusy] = useState(false)
  const [refused, setRefused] = useState('')

  const confirm = () => {
    if (!token || busy) return
    setBusy(true)
    setRefused('')
    api.confirmWeeklyAction(token).then(
      (res) => setStatus(res.status),
      (err: ApiError) => {
        if (err.status === 404) info.reload()
        else setRefused(err.message)
      },
    ).finally(() => setBusy(false))
  }

  const effectiveStatus = status ?? (info.data?.used ? 'used' : null)

  let body = null
  if (info.missing) {
    body = (
      <>
        <p className="text-soft">{t.action.expired}</p>
        <Link to="/home" className="btn-quiet w-full">{t.action.openApp}</Link>
      </>
    )
  } else if (info.error) {
    body = (
      <>
        <p className="text-soft">{info.error}</p>
        <button type="button" className="btn-quiet w-full" onClick={info.reload}>{t.common.tryAgain}</button>
      </>
    )
  } else if (info.data) {
    if (effectiveStatus) {
      const msg = effectiveStatus === 'done' ? t.action.done : effectiveStatus === 'used' ? t.action.used : t.action.gone
      body = (
        <>
          <p role="status" className="flex items-center justify-center gap-2 text-base font-medium">
            {effectiveStatus === 'done' && (
              <span className="grid size-6 shrink-0 place-items-center rounded-full bg-leaf text-white">
                <Check className="size-3.5" strokeWidth={3} />
              </span>
            )}
            {msg}
          </p>
          <Link to="/home" className="btn-quiet w-full">{t.action.openApp}</Link>
        </>
      )
    } else {
      const btnLabel = info.data.do.startsWith('unsubscribe') ? t.action.unsubscribe : t.action.confirm
      body = (
        <>
          <p className="text-base text-ink">{info.data.what}</p>
          {refused && <p role="alert" className="text-sm font-medium text-red-700">{refused}</p>}
          <button type="button" className="btn-lime w-full" disabled={busy} aria-busy={busy} onClick={confirm}>
            <span className="relative">{busy ? t.action.working : btnLabel}</span>
          </button>
        </>
      )
    }
  }

  return (
    <div className="relative grid min-h-dvh place-items-center p-4">
      <LangSwitch className="absolute right-4 top-4" />
      <div className="grid w-full max-w-[26rem] gap-5">
        <div className="glass grid justify-items-center gap-5 p-7 text-center sm:p-9">
          <FluidOrb size={88} color="#60a5fa" className="shadow-[0_22px_36px_-16px_rgb(96_165_250/0.85)]" />
          <h1 className="text-[1.75rem] font-light leading-tight tracking-tight">{t.action.title}</h1>
          {body}
        </div>
        <div className="grid justify-items-center gap-2">
          <LegalLinks />
          <Credit />
        </div>
      </div>
    </div>
  )
}
