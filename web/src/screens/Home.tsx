import { Link, useNavigate } from 'react-router'

import { HeldNotice } from '@/components/Plan'
import { AnimatedCounter } from '@/components/ui/animated-counter'
import { api } from '@/lib/api'
import { useI18n } from '@/lib/i18n'
import { cn } from '@/lib/utils'
import { firstName, monthName } from '@/lib/words'
import { useSession, useStore } from '@/store'

import { FirstHead, FirstPaper, Ghost, Samples, useFirst } from './first'
import { ComingUp, Missing, Paid, SuggestedMatches, Waiting } from './money'
import { AskBox, Chips, DocList, DropOrb, Trouble, turn, UploadNotice, useLoad, useMedia } from './parts'

/** The first screen. Its parts arrive in the order they are read: the greeting, the question, the sheet of sums and
 *  dates, then the panel where files come in (`turn`). The layout itself is `.home` in index.css. A new account's
 *  first minutes happen here too, each part in its first state (first.tsx). */
export function Home() {
  const { session } = useSession()
  const { list, listError, reload, overview } = useStore()
  const { t, lang } = useI18n()
  const navigate = useNavigate()
  // After "Skip for now" on the first visit, Home says what is missing.
  const identity = useLoad(api.identity, [])
  const first = useFirst()
  const wide = useMedia('(min-width: 64rem)')
  const hour = new Date().getHours()
  const hello = hour < 12 ? t.home.morning : hour < 18 ? t.home.afternoon : t.home.evening
  const ask = (question: string) => navigate(`/chat?q=${encodeURIComponent(question)}`)
  const read = list?.read ?? 0
  // There is money to show once you sent an invoice in the last twelve months.
  const money = !!overview?.totals.length
  const coming = !!overview?.upcoming.some((fact) => fact.happens_at)
  const hasMissing = !!overview?.missing.length
  const invite = first?.phase === 'invite'
  // A file on its way, or read, has its card. One that did not go through is said in the heading, with what to do.
  const paper = first && (first.phase === 'reading' || first.phase === 'read') ? first : null
  // While an account is young, a column of the sheet with nothing in it yet says what it will hold, as an example.
  // ponytail: ten files is the line; past it an empty column is simply left out, as before.
  const young = !!first || (!!overview && !!list && list.total < 10)
  const waiting = overview?.changes_waiting ?? 0

  return (
    <div className="home" data-first={first?.phase}>
      <header className={cn('px-1 [grid-area:head]', invite ? 'max-lg:text-center lg:self-center' : 'self-end')}>
        {first ? <FirstHead first={first} /> : (
          <>
            <h1 className="rise text-[1.9rem] font-light leading-[1.1] tracking-tight sm:text-[2.7rem] low:text-[2.1rem]">{hello}, {firstName(session!.user.name)}</h1>
            <p className="rise mt-2 text-soft max-lg:max-w-[34ch] low:mt-1" style={turn(1)}>
              <AnimatedCounter value={read} className="font-semibold text-ink" /> {t.home.read(read)}
            </p>
          </>
        )}
      </header>

      <div className="grid min-w-0 gap-3 [grid-area:ask]">
        {/* The first paper takes the question's place until it has said what is in it: its own questions are on it. */}
        {paper && <FirstPaper key={paper.lead.id} first={paper} onAsk={ask} />}
        {!first && (
          <>
            <div className="rise" style={turn(2)}><AskBox onAsk={ask} /></div>
            {/* In a low window the chips step aside: the question box already shows them one after another. */}
            <div className="low:hidden"><Chips items={[...t.suggestions]} onPick={ask} from={3} /></div>
          </>
        )}
        <HeldNotice />
        {identity.data?.entities.length === 0 && money && (
          <p className="glass flex flex-wrap items-center justify-between gap-3 px-4 py-3">
            <span className="text-soft">{t.home.who}</span>
            <Link to="/me" className="btn-quiet text-sm">{t.home.sayWho}</Link>
          </p>
        )}
        {waiting > 0 && (
          <p className="glass flex flex-wrap items-center justify-between gap-3 px-4 py-3">
            <span className="font-medium text-ink">{t.home.changesWaiting(waiting)}</span>
            <Link to="/corrections" className="btn-quiet text-sm">{t.home.reviewChanges}</Link>
          </p>
        )}
        {overview && !first && <SuggestedMatches overview={overview} />}
      </div>

      {/* The sheet: what was paid and who has not, then the dates that come next. A column comes when there is
          something to put in it. On a phone it waits for the sums, so it is never an empty box. */}
      <div className={cn('desk glass lay [grid-area:desk]', !overview && !first && 'max-lg:hidden')} style={turn(3)}>
        {/* Until the sums come, their two columns keep their place. */}
        {!overview && !first && <><section aria-hidden /><section aria-hidden className="lg:grow-[1.15]" /></>}
        {money ? (
          <section className="rise" style={turn(4)}>
            <Paid overview={overview!} />
            <Waiting overview={overview!} />
          </section>
        ) : first ? (
          <section className="rise" style={turn(4)}><Ghost kind="paid" /></section>
        ) : overview && (
          <section aria-labelledby="home-sent-invoices" className="rise" style={turn(4)}>
            <h2 id="home-sent-invoices" className="font-semibold">{t.money.sentInvoices}</h2>
            <p className="text-[13px] text-soft">{monthName(overview.since, lang)} – {monthName(overview.months.at(-1)!.month, lang)}</p>
            <p className="mt-3 text-sm text-soft">{t.money.noneSent}</p>
            <Link to="/me" className="btn-quiet mt-3 self-start text-sm">{t.nav.me}</Link>
            <Waiting overview={overview} />
          </section>
        )}
        {coming ? (
          <section className="rise lg:grow-[1.15]" style={turn(5)}><ComingUp overview={overview!} /></section>
        ) : young && (
          <section className="rise" style={turn(5)}><Ghost kind="coming" /></section>
        )}
        {hasMissing ? (
          <section className="rise lg:grow-[1.15]" style={turn(6)}><Missing overview={overview!} /></section>
        ) : young && (
          // Three examples side by side need a wide window: a narrow one keeps the first two.
          <section className="rise lg:max-xl:hidden" style={turn(6)}><Ghost kind="missing" /></section>
        )}
      </div>

      {/* Where files come in, and where the last ones lie: one tall sky panel on a computer. On a phone it is no box:
          the bubble sits by the greeting and the list closes the page (`.side` in index.css). Before the first file
          the bubble is larger and calls for it, and the kinds of paper it takes lie where the list will be. While the
          first paper has the screen, a phone does without the bubble: the card has its own button. */}
      <aside className="side glass sky lay" style={turn(4)}>
        {(wide || !first || invite) && <DropOrb size={invite && wide ? 152 : 124} calling={invite} />}
        {invite ? <Samples /> : (
          <section className="rise" style={turn(6)}>
            {listError && !list ? (
              <Trouble onRetry={reload}>{listError}</Trouble>
            ) : (
              <DocList
                column
                title={t.home.recent}
                docs={list?.documents ?? []}
                empty={list ? t.home.recentEmpty : t.common.loadingDocs}
                action={<Link to="/documents" className="-my-2.5 py-2.5 pl-3 text-sm text-soft underline underline-offset-2">{t.home.all}</Link>}
              />
            )}
          </section>
        )}
      </aside>

      <UploadNotice className={cn('rise [grid-area:note] lg:text-center', invite && 'text-center')} style={turn(7)} />
    </div>
  )
}
