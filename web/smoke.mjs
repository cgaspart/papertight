// Browser check against the real server: sign-in, every screen at two widths, an upload, the chat's handling of its
// stream, a correction applied and undone, a company removed and brought back, Who I am saved.
//
// Before the first run, and whenever you want a clean slate, seed the server's database (see tests/seed_demo.py):
//     python -m tests.seed_demo        → writes DATA_DIR/demo-seed.json, which this script reads (SEED=/path overrides)
// Then, with the app reachable (the Vite dev server, or the built app served by FastAPI; APP_URL overrides):
//     npm run smoke
// A run deletes the small file it uploads, so it leaves nothing behind. Only /api/chat is stubbed, with a stream in the
// documented shape delivered in pieces, so the check costs nothing and needs no model. CHROMIUM=/path/to/chrome
// overrides the browser.
import { globSync, readFileSync } from 'node:fs'
import os from 'node:os'
import { chromium } from 'playwright-core'

const base = process.env.APP_URL ?? 'http://127.0.0.1:5173'
const seedFile = process.env.SEED ?? new URL('../data/demo-seed.json', import.meta.url)
let seed
try {
  seed = JSON.parse(readFileSync(seedFile, 'utf8'))
} catch {
  console.error(`No seed at ${seedFile}. Run \`python -m tests.seed_demo\` against the server's database first.`)
  process.exit(1)
}
const { documents: doc, elements } = seed

const executablePath =
  process.env.CHROMIUM ?? globSync(`${os.homedir()}/Library/Caches/ms-playwright/chromium_headless_shell-*/*/chrome-headless-shell`).at(-1)
const browser = await chromium.launch({ executablePath })
const failures = []
const check = (ok, what) => (ok ? console.log('ok  ', what) : (failures.push(what), console.log('FAIL', what)))
const seen = (page, text, timeout = 5000) => page.getByText(text).first().waitFor({ timeout }).then(() => true, () => false)
const gone = (page, text) => page.getByText(text).first().waitFor({ state: 'detached', timeout: 5000 }).then(() => true, () => false)

async function open(context, path) {
  const page = await context.newPage()
  page.setDefaultTimeout(5000)
  page.errors = []
  page.on('pageerror', (e) => page.errors.push(String(e)))
  await page.goto(base + path)
  return page
}
const newContext = async (width, storageState) => {
  const context = await browser.newContext({ viewport: { width, height: 860 }, storageState, locale: 'en-GB' })
  // Newer browsers return a Promise from scrollIntoView. The cached build does not, which once hid a crash in Chat.
  // English is pinned too, so a French machine does not change the sentences these checks look for.
  await context.addInitScript(() => {
    Element.prototype.scrollIntoView = () => Promise.resolve()
    localStorage.setItem('papertight.lang', 'en')
  })
  return context
}
const errorsOf = (page) => (page.errors.length ? `: ${page.errors[0]}` : '')

// Sign-in: refused with a wrong password, then let in.
const guest = await newContext(1280)
const door = await open(guest, '/documents')
check(await seen(door, 'Sign in to your documents') && new URL(door.url()).pathname === '/sign-in', 'a screen opened without a session leads to sign-in')
check(await door.title().then((t) => t.includes('papertight')) && await seen(door, 'papertight'), 'sign-in and the browser tab show papertight')
check(await door.getByRole('link', { name: 'Continue with Google' }).getAttribute('href') === '/auth/google', 'sign-in offers Continue with Google, a plain link to the server')
const refusedByGoogle = await open(guest, '/sign-in?google=cancelled')
check(await seen(refusedByGoogle, 'Google sign-in was cancelled.'), 'back from Google without an account, sign-in says why')
await refusedByGoogle.close()
await door.getByLabel('Email address').fill(seed.email)
await door.getByLabel('Password', { exact: true }).fill('not the password')
await door.getByRole('button', { name: 'Sign in' }).click()
check(await seen(door, 'Wrong email or password') && new URL(door.url()).pathname === '/sign-in', 'sign-in is refused with a wrong password, in the server\'s words')
await door.getByLabel('Password', { exact: true }).fill(seed.password)
await door.getByRole('button', { name: 'Sign in' }).click()
check(await seen(door, 'All documents') && new URL(door.url()).pathname === '/documents', 'the right password signs in and returns to the screen asked for')
check((await door.getByText('Admin').count()) === 0 && (await door.getByText('GPU machines').count()) === 0 && (await door.getByText('Telemetry').count()) === 0, 'a guest sees no link to the admin pages')
const signedIn = await guest.storageState()
const api = (path) => guest.request.get(base + path).then((r) => r.json())
const company = (await api('/api/entities')).entities.find((e) => e.name === seed.company.name)
await door.close()

// Review a real transfer, follow its statement evidence, then undo the allocation.
const paymentPage = await open(guest, `/documents/${doc.invoice}`)
const panel = paymentPage.locator('section[id^="payments-"]')
check(await seen(panel, 'No payment matched'), 'an invoice without payment evidence has an unknown payment status')
await panel.getByRole('button', { name: 'Match a statement line' }).click()
// The search runs as it is typed, and the line's own amount is proposed: nothing to type, in any currency.
await panel.getByRole('searchbox').fill('ACOMPTE CUISINE')
await panel.getByRole('button', { name: /LEFEVRE SOLDE CUISINE/ }).waitFor({ state: 'detached' })
await panel.getByRole('button', { name: /VIR LEFEVRE ACOMPTE CUISINE/ }).click()
check(await seen(panel, 'This line counts €250.00 toward this invoice. €1,958.00 will remain to match.'), 'a deposit in the invoice currency is proposed at its own amount')
await panel.getByRole('button', { name: 'Confirm payment' }).click()
check(await seen(panel, 'Partially paid') && await seen(panel, /remaining to match.*1,958/), 'a confirmed deposit reduces the amount left to match')
const paymentSource = panel.getByRole('link', { name: 'VIR LEFEVRE ACOMPTE CUISINE' })
await paymentSource.click()
const bankAnchor = new URL(paymentPage.url()).hash
check(/^#bank-\d+$/.test(bankAnchor) && await seen(paymentPage.locator(bankAnchor), 'VIR LEFEVRE ACOMPTE CUISINE'), 'a confirmed payment opens the exact statement row')
await paymentPage.goBack()
await panel.getByRole('button', { name: 'Match a statement line' }).click()
await panel.getByRole('button', { name: /LEFEVRE SOLDE CUISINE/ }).click()
check(await seen(panel, /This US\$[\d,.]+ line settles the €1,958\.00 still to match\. No exchange rate is applied/), 'a line in another currency is proposed as settling the balance, with no rate made up')
await panel.getByRole('button', { name: 'Change the amount' }).click()
const fxAmount = panel.getByLabel('Amount applied to this invoice (EUR)')
check(await fxAmount.inputValue() === '1958' && await fxAmount.getAttribute('max') === '1958', 'the proposed amount can be changed, in the invoice currency, up to the balance')
await panel.getByRole('button', { name: 'Confirm payment' }).click()
check(await seen(panel, 'Paid in full'), 'two statement payments in different currencies can settle the invoice')
await panel.getByRole('listitem').filter({ hasText: 'LEFEVRE SOLDE CUISINE' }).getByRole('button', { name: 'Undo confirmation' }).click()
check(await seen(panel, 'Partially paid'), 'undoing the final payment preserves the deposit')
await panel.getByRole('button', { name: 'Undo confirmation' }).click()
check(await seen(panel, 'No payment matched'), 'undo removes the confirmed amount from the invoice')
await paymentPage.close()

// Every screen, wide and on a phone: its own words are there, nothing throws, nothing is wider than the phone.
const screens = {
  '/': 'documents read',
  '/documents': 'All documents',
  [`/documents/${doc.invoice}`]: 'Invoice you sent',
  [`/documents/${doc.statement}`]: 'VIR SEPA SCI LES TILLEULS FACT 2026-027',
  [`/documents/${doc.email}`]: 'Files found inside it',
  [`/documents/${doc.receipt}`]: 'No need to stay: it is filed once it is read',
  [`/documents/${doc.failed}`]: 'papertight could not read this file',
  [`/documents/${doc.unsupported}`]: 'cannot read this kind of file yet',
  '/documents/999999999': 'This document is not here',
  '/chat': 'Ask anything',
  '/people': 'Everyone papertight found',
  [`/entities/${company.id}`]: 'They invoiced you',
  '/me': 'Your name',
  '/corrections': 'No longer fit',
  '/welcome': 'First, who are you?',
  '/nowhere': 'This page does not exist',
}
const outside = {
  [`/invite/${seed.invite}`]: 'Welcome, Sam',
  '/invite/not-a-link': 'This link no longer works',
  '/sign-in': 'Sign in to your documents',
}
for (const width of [1280, 390]) {
  for (const [paths, state] of [[screens, signedIn], [outside, undefined]]) {
    const context = await newContext(width, state)
    for (const [path, text] of Object.entries(paths)) {
      const page = await open(context, path)
      const shown = await seen(page, text)
      const fits = await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth + 1)
      check(shown && fits && !page.errors.length, `${path.replace(seed.invite, '<invite>')} at ${width}px${shown ? '' : ': its text is missing'}${fits ? '' : ': wider than the screen'}${errorsOf(page)}`)
      await page.close()
    }
    await context.close()
  }
}

// What the session says decides the first visit and the owner's link.
const stubbed = await newContext(1280, signedIn)
let user = {}
await stubbed.route('**/api/session', async (route) => {
  const real = await (await route.fetch()).json()
  await route.fulfill({ json: { ...real, ...(user.is_admin ? { telemetry_enabled: true } : {}), user: { ...real.user, ...user } } })
})
user = { first_visit_done: false }
const first = await open(stubbed, '/')
check(await seen(first, 'First, who are you?') && new URL(first.url()).pathname === '/welcome', 'someone who has not said who they are is sent to the first visit')
await first.close()
user = { is_admin: true }
const owner = await open(stubbed, '/')
check((await owner.getByRole('link', { name: /Admin.*On/ }).getAttribute('href').catch(() => null)) === '/admin/telemetry', 'an admin gets the unified Admin link showing telemetry is on')
await stubbed.close()

// Home adds up what the server says: the paid sum counts up in the glass, the unpaid invoice is listed with its
// client, and the lists say the same. Read from the server, so the check holds whatever today's date is.
const sums = await api('/api/overview')
const amount = (n, currency) => new Intl.NumberFormat('en-GB', { style: 'currency', currency }).format(n)
const home = await open(guest, '/')
if (sums.totals.length) {
  const [{ currency, invoiced, paid }] = sums.totals
  check(await seen(home, `of ${amount(invoiced, currency)} invoiced`) && await seen(home, amount(paid, currency), 8000), 'Home shows how much of what you invoiced was paid')
  const [late] = sums.waiting
  const list = home.locator('main section', { hasText: 'Waiting for payment' })
  check(!late || (await seen(list, late.counterparty_name) && await seen(list, amount(late.remaining_amount, late.currency))), 'Home lists who has not paid yet, and how much')
  check(!sums.upcoming.length || await seen(home.locator('main section', { hasText: 'Coming up' }), sums.upcoming[0].value), 'Home lists the dates that come next')
} else check((await home.getByText('Waiting for payment').count()) === 0, 'Home adds nothing up when no invoice was sent in the last 12 months')
check(!home.errors.length, `home stays free of errors${errorsOf(home)}`)
await home.close()
const filed = await open(guest, '/documents')
check(await seen(filed, 'Invoice you sent to Mme Lefèvre') && await seen(filed.locator('main li', { hasText: 'Invoice 2026-031' }), '€2,208.00'), 'a filed invoice says who it is to and its total in the list')
await filed.close()
const clients = await open(guest, '/people')
const owing = (await api('/api/entities')).entities.find((e) => e.waiting > 0)
// The flag is written twice, once for a phone and once for a wide screen: the one this window shows is the one checked.
const flagged = () => clients.locator('main li', { hasText: owing.name }).getByText(/invoices? not paid yet/).filter({ visible: true }).first().waitFor().then(() => true, () => false)
check(!owing || await flagged(), 'a client with an unpaid invoice is flagged in the list')
await clients.close()

// An upload shows up in the list, and the same file again is said to be there already.
const docs = await open(guest, '/documents')
await docs.getByRole('button', { name: /^Invoices / }).click()
// The period is the button at the end of the search bar: it opens a year of months, and one press picks and closes.
await docs.getByRole('button', { name: 'Any time' }).click()
await docs.getByRole('dialog', { name: 'When' }).getByRole('button', { name: /^October 2026, / }).click()
const october = docs.getByRole('button', { name: 'October 2026', exact: true })
check(await october.waitFor().then(() => true, () => false) && await docs.getByRole('dialog').count() === 0 && /year=2026&month=10/.test(docs.url()),
  'a month is picked in one press, its year with it, and the search bar says which')
const octoberInvoice = docs.getByRole('link', { name: /Invoice 2026-031, Lefèvre/ })
await octoberInvoice.waitFor()
check(await octoberInvoice.isVisible(), 'the October invoice is filed by its document date')
const searchArchive = docs.getByRole('searchbox', { name: 'Search filenames or document text' })
await searchArchive.fill('2026-031')
await docs.waitForURL(/q=2026-031/)
// At this width the list has the file beside it: a press picks it there, and "Open" leads to its own screen.
await octoberInvoice.click()
const beside = docs.getByRole('region', { name: 'Invoice 2026-031, Lefèvre.pdf' })
check(await seen(beside, 'Invoice you sent') && await seen(beside, '€2,208.00') && new URL(docs.url()).pathname === '/documents' && /open=\d+/.test(docs.url()),
  'a press on a file shows it beside the list, with what was read in it')
await beside.getByRole('link', { name: 'Open', exact: true }).click()
await docs.getByRole('heading', { level: 1, name: 'Invoice 2026-031, Lefèvre.pdf' }).waitFor()
await docs.goBack()
await octoberInvoice.waitFor()
check(await docs.getByRole('searchbox').inputValue() === '2026-031' && await october.isVisible() && await seen(docs, 'Results for “2026-031”, Invoices, October 2026'),
  'returning from a document restores the folder, month and filename search')
await searchArchive.fill('payable')
const passage = docs.getByRole('link', { name: /Open matching passage.*payable/i })
await passage.waitFor()
check(await passage.locator('mark').first().innerText() === 'payable', 'the searched word is marked in the passage found')
check(await passage.getAttribute('href') === `/documents/${doc.invoice}#e${elements.invoice_total}`, 'a content-only search cites the matching invoice passage')
await passage.click()
check(await seen(docs.locator(`details[open] #e${elements.invoice_total}`), 'payable à 30 jours'), 'opening the passage expands the extracted text at the matching element')
await docs.locator('main header').getByRole('link', { name: 'Documents', exact: true }).click()
await passage.waitFor()
check(await searchArchive.inputValue() === 'payable' && await october.isVisible(),
  'the document back link restores the passage search and its date filter')
await docs.getByRole('button', { name: 'Clear filters' }).click()
await docs.getByRole('button', { name: 'Clear filters' }).waitFor({ state: 'detached' })
await searchArchive.fill('2026-051')
const mailResult = docs.locator('main li').filter({ has: docs.getByRole('link', { name: /Garage panel, quote attached/ }) })
await mailResult.getByRole('link', { name: /Open matching passage.*2026-051/i }).click()
await docs.getByRole('heading', { level: 1, name: 'Quote, garage panel.pdf' }).waitFor()
check(await seen(docs.locator('details[open]'), 'Devis n° 2026-051'),
  'a matching attachment files under its email and the passage opens the attachment itself')
await docs.goto(base + '/documents?limit=2')
const listedFiles = docs.locator('main li a[href^="/documents/"]')
await listedFiles.first().waitFor()
const firstFile = await listedFiles.first().getAttribute('href')
await docs.getByRole('button', { name: 'Next page', exact: true }).click()
await docs.getByRole('button', { name: 'Previous page', exact: true }).waitFor()
await docs.locator(`main li a[href="${firstFile}"]`).waitFor({ state: 'detached' })
await listedFiles.first().waitFor()
check(await listedFiles.first().getAttribute('href') !== firstFile, 'the next archive page lists older documents')
await docs.getByRole('button', { name: 'Previous page', exact: true }).click()
await docs.locator(`main li a[href="${firstFile}"]`).waitFor()
check(await listedFiles.first().getAttribute('href') === firstFile, 'the previous archive page restores the same files')
await docs.goto(base + '/documents')
const name = `Smoke check ${Date.now()}.txt`
const file = { name, mimeType: 'text/plain', buffer: Buffer.from(`A note for the smoke check, ${name}`) }
await docs.locator('input[type=file]').setInputFiles(file)
check(await seen(docs, '1 file added'), 'an upload is counted in a toast')
// Beside the list a line is short: it names the stage. Picked, the file says beside the list what that stage does.
const fresh = docs.locator('main li', { hasText: name })
check(await seen(fresh, /Unboxing|First glance|Warming up the reader|In line for the reader|Deep read|Connecting the dots/), 'the uploaded file is in the list, at a reading stage')
await fresh.getByRole('link').first().click()
check(await seen(docs.getByRole('region', { name }), /Opening your file|You can already ask|Finding who, what|No need to stay|Another document is being read|Every page/), 'picked, it says beside the list what is being done with it')
const asksAgain = () => docs.waitForRequest((r) => r.method() === 'GET' && new URL(r.url()).pathname === '/api/documents', { timeout: 4500 }).then(() => true, () => false)
// With a worker running the file is ready within seconds and the refreshing stops; without one it goes on.
const refreshed = await asksAgain()
const settled = (await asksAgain()) || (await seen(docs.locator('main li', { hasText: name }), 'Filed'))
check(refreshed && settled, 'while a file is being read the list is asked for again every 3 seconds, until it is ready')
await docs.locator('input[type=file]').setInputFiles(file)
check(await seen(docs, 'papertight already has this file.'), 'the same file again is said to be there already')
// Deleting it from beside the list takes it away for good, so a run leaves nothing behind.
await docs.locator('main li', { hasText: name }).getByRole('link').first().click()
await docs.getByRole('heading', { name }).waitFor()
await docs.waitForURL(/open=\d+/)
const uploaded = new URL(docs.url()).searchParams.get('open')
await docs.getByRole('button', { name: 'Delete', exact: true }).click()
await docs.getByLabel('Confirm delete').click()
check(await seen(docs, `${name} deleted`) && new URL(docs.url()).pathname === '/documents', 'deleting a document goes back to the list and says so')
check(await gone(docs.locator('main'), name), 'the deleted document is off the list')
check((await guest.request.get(`${base}/api/documents/${uploaded}`)).status() === 404, 'the deleted document is gone on the server too')
check(!docs.errors.length, `documents stays free of errors${errorsOf(docs)}`)
const mailIn = await docs.evaluate(() => fetch('/api/session').then((r) => r.json()).then((s) => s.mail_in ?? null))
if (mailIn) {
  check(await seen(docs, mailIn) && await seen(docs, 'Or email them in'), 'documents shows the person\'s mail-in address')
} else check((await docs.getByText('Or email them in').count()) === 0, 'no mail-in line when mail-in is off')
await docs.close()

// Chat. The stream is the documented one, one JSON object per line, handed over in pieces that cut lines in two.
const FAILED = { type: 'error', text: 'Something went wrong while answering. Please try again.', ending: 'error', status: null, seconds: 0 }
const step = (tool, extra = {}) => ({ type: 'step', tool, args: {}, summary: 'ok', seconds: 0.1, failed: false, ...extra })
const answer = (text, extra = {}) => ({
  type: 'answer', text, html: 'never shown', cut: false, seconds: 8.3, ending: 'answered', blank: false,
  cited_elements: [], cited_documents: [], element_documents: {}, document_names: {}, ...extra,
})
const OWES = `Mme Lefèvre has an invoice for **2 208,00 EUR** [e${elements.invoice_total}, d${doc.invoice}]. October's statement includes a deposit to review [d${doc.statement}]. An id nobody read stays text [e999999999], and so does [a link of the model's own](/documents/1).`
const scripts = [
  [step('search'), step('open', { document: { id: doc.invoice, filename: 'Invoice 2026-031, Lefèvre.pdf' } }), step('sql'),
   answer(OWES, {
     cited_elements: [elements.invoice_total], cited_documents: [doc.statement, doc.invoice],
     element_documents: { [elements.invoice_total]: doc.invoice },
     document_names: { [doc.invoice]: 'Invoice 2026-031, Lefèvre.pdf', [doc.statement]: 'Bank statement, October.csv' },
   })],
  [step('correct_record'), { type: 'proposal', proposal: seed.proposal }, answer('Check the change below and apply it if it is right.', { cut: true })],
  [step('search'), FAILED],
  [answer('Asked again, answered.')],
]
const chatting = await newContext(1280, signedIn)
await chatting.addInitScript((scripts) => {
  const real = window.fetch
  const pause = (ms) => new Promise((done) => setTimeout(done, ms))
  window.asked = []
  window.fetch = (input, init) => {
    if (!String(input).endsWith('/api/chat')) return real(input, init)
    window.asked.push(JSON.parse(init.body))
    const script = scripts[window.asked.length - 1] ?? []
    const bytes = new TextEncoder()
    const body = new ReadableStream({
      async start(stream) {
        for (const event of script) {
          const line = `${JSON.stringify(event)}\n`
          stream.enqueue(bytes.encode(line.slice(0, 9)))
          await pause(120)
          stream.enqueue(bytes.encode(line.slice(9)))
          await pause(event.type === 'step' ? 700 : 100)
        }
        stream.close()
      },
    })
    return Promise.resolve(new Response(body, { status: 200, headers: { 'content-type': 'application/x-ndjson' } }))
  }
}, scripts)
const chat = await open(chatting, '/chat')
const ask = async (question) => { await chat.getByRole('textbox').fill(question); await chat.keyboard.press('Enter') }

await ask('Who still owes me money?')
check(await seen(chat, 'Searching your documents'), 'a search step reads "Searching your documents"')
check(await seen(chat, 'Reading') && await seen(chat, 'Invoice 2026-031, Lefèvre.pdf'), 'an open step reads "Reading" and the file\'s name')
check(await seen(chat, 'Looking through your records'), 'a query step reads "Looking through your records"')
check(await seen(chat, 'Mme Lefèvre has an invoice') && await seen(chat, 'Worked for 8 seconds'), 'the answer arrives, with how long it took')
const reply = chat.locator('article').first()
check(await seen(reply, 'link of the model', 20000), 'the answer writes itself in to its last word')
// At this width the sources have their own panel beside the conversation, not cards under the answer.
const sources = chat.getByRole('complementary', { name: 'Sources' })
check((await reply.locator('a[href^="/documents/"]').count()) === 2 && (await sources.getByRole('button').count()) === 2,
  'the citations become numbered links (a document cited beside its own passage gets one), with two sources beside the conversation')
check(await seen(reply, '[e999999999]') && (await reply.getByRole('link', { name: /link of the model/ }).count()) === 0 && !(await reply.innerText()).includes('never shown'),
  'an id the server did not list stays text, a link the model wrote is no link, and the old HTML is never used')
check(await seen(sources, 'Bank statement, October.csv') && await seen(sources, '1 passage cited') && await seen(sources, 'The whole document'), 'the sources name the cited files')
await sources.getByRole('button', { name: /Bank statement, October/ }).click()
await reply.locator(`a[href="/documents/${doc.invoice}#e${elements.invoice_total}"]`).first().click()
check(await sources.getByRole('button', { name: /Invoice 2026-031/ }).getAttribute('aria-pressed') === 'true' && await seen(sources, 'Total TTC 2 208,00 EUR, payable') && new URL(chat.url()).pathname === '/chat',
  'a citation shows its source beside the answer, with the passage it cites')
await sources.getByRole('link', { name: 'Open', exact: true }).click()
const cited = chat.locator(`details[open] #e${elements.invoice_total}`)
check(await cited.waitFor().then(() => cited.evaluate((el) => el.className.includes('bg-sky')), () => false) && await seen(chat, 'Total TTC 2 208,00 EUR, payable'),
  'the source opens its document at the cited piece of text, highlighted')
await chat.goBack()
check(await seen(chat, 'Mme Lefèvre has an invoice'), 'the conversation is still there after a visit to the document')

await ask('The kitchen quote should total 2 280, not 2 208.')
check(await seen(chat, 'Preparing a correction'), 'a correction step reads "Preparing a correction"')
check(await seen(chat, 'Correct quote on Quote, kitchen rewiring.pdf') && await seen(chat, 'Total') && await seen(chat, '€2,280.00'), 'the correction card has its title and its row in plain words, the amount as the app writes money')
check(await seen(chat, 'this answer may be incomplete'), 'an answer that was cut short says so')
const sent = await chat.evaluate(() => window.asked[1])
check(sent.question.startsWith('The kitchen quote') && sent.history.length === 1 && sent.history[0].question === 'Who still owes me money?' && sent.history[0].answer.includes('[e'),
  'the earlier turn is sent as history, with the answer\'s own text')
await chat.getByRole('button', { name: 'Apply' }).click()
check(await seen(chat, 'Applied. papertight will remember this.'), 'a correction is applied on the server')
const applied = (await api('/api/corrections')).entries.find((e) => e.evidence === 'The kitchen quote should total 2 280, not 2 208.')
check(applied?.status === 'active' || applied?.status === 'revoked', 'the applied correction is in the server\'s list')
await chat.getByRole('button', { name: 'Undo' }).last().click()
check(await seen(chat, 'Undone. Nothing is changed.'), 'the correction is undone from its card')
check((await api('/api/corrections')).entries.find((e) => e.id === applied?.id)?.status === 'revoked', 'the server has the correction as undone')

await ask('And in September?')
check(await seen(chat, 'Something went wrong while answering, so there is no answer.'), 'an error event becomes a plain sentence')
await chat.getByRole('button', { name: 'Ask again' }).click()
check(await seen(chat, 'Asked again, answered.') && await gone(chat, 'Something went wrong while answering'), 'Ask again asks the same question and replaces the failed turn')
check((await chat.evaluate(() => window.asked[3].question)) === 'And in September?', 'the question asked again is the same one')
check(!chat.errors.length, `chat stays free of errors${errorsOf(chat)}`)
await chatting.close()

// The corrections screen leads with the person's own words.
const ledger = await open(guest, '/corrections')
check(await seen(ledger, 'The garage quote is 1 230, not 1 320.') && await seen(ledger, 'The document reads differently now') && !(await ledger.locator('main').innerText()).includes('doc:'),
  'corrections lead with what the person said, say why one no longer fits, and show no internal key')
await ledger.close()

// A company is removed from its own page (the list has no bins), then brought back with the toast's Undo.
const people = await open(guest, '/people')
const row = people.locator('main li', { hasText: seed.company.name }) // not the toast, which names the company too
await row.waitFor()
check((await people.locator('main li [data-slot=delete-button]').count()) === 0, 'companies & people has no bin on its lines')
await row.getByRole('link').click()
await people.locator('main header').getByRole('button', { name: 'Delete', exact: true }).click()
await people.getByLabel('Confirm delete').click()
check(await seen(people, `${seed.company.name} removed`) && new URL(people.url()).pathname === '/people' && await row.waitFor({ state: 'detached' }).then(() => true, () => false),
  'a company is removed from its own page, which leads back to the list, on the server too')
check(!(await api('/api/entities')).entities.some((e) => e.name === seed.company.name), 'the server no longer lists the removed company')
await people.getByRole('button', { name: 'Undo' }).click()
check(await seen(people, `${seed.company.name} is back`) && await row.waitFor().then(() => true, () => false), 'Undo brings the company back')
check(!people.errors.length, `companies & people stays free of errors${errorsOf(people)}`)
await people.close()

// Who I am: a refused save lists what is wrong; a good one keeps what the screen does not edit.
const before = (await api('/api/identity')).entities
const me = await open(guest, '/me')
const numbers = me.getByLabel('Numbers and addresses that identify it')
await numbers.waitFor()
const good = await numbers.inputValue()
await numbers.fill(`${good}\nsiren: 12`)
await me.getByRole('button', { name: 'Save' }).click()
check(await seen(me, 'Nothing was saved') && await seen(me, 'SIREN needs 9 digits'), 'a refused save shows the server\'s sentence and its list of errors')
await numbers.fill(good)
await me.getByLabel('Other names it goes by').fill('Roux Elec, Roux EI')
await me.getByRole('button', { name: 'Save' }).click()
check(await seen(me, 'Saved'), 'Who I am is saved')
check(await seen(me, 'no longer fits') && (await me.getByRole('link', { name: 'Look at your corrections' }).getAttribute('href')) === '/corrections',
  'a save that leaves a correction not fitting points to the corrections screen')
const after = (await api('/api/identity')).entities
const strip = (list) => list.map(({ id, aliases, ...rest }) => rest)
check(JSON.stringify(strip(after)) === JSON.stringify(strip(before)) && after[1].aliases.join() === 'Roux Elec,Roux EI' && after[1].owned_by === 'Camille Roux' && after[0].identifiers.includes('@'),
  'the save changed the other names and nothing else: "owned by" and the person\'s identifiers are as they were')
check(!me.errors.length, `who I am stays free of errors${errorsOf(me)}`)

// A session that ends in the middle of a visit (here: its cookie is gone) leads to sign-in at the next thing asked.
const lapsed = await newContext(1280)
await lapsed.request.post(`${base}/api/login`, { data: { email: seed.email, password: seed.password } })
const visit = await open(lapsed, '/documents')
await visit.getByRole('link', { name: /Invoice 2026-031, Lefèvre/ }).waitFor()
await lapsed.clearCookies()
// A pending document request can also observe the expired session before the navigation click lands.
await Promise.race([
  visit.waitForURL('**/sign-in'),
  visit.getByRole('link', { name: 'Companies & people' }).click(),
])
check(await seen(visit, 'Sign in to your documents') && new URL(visit.url()).pathname === '/sign-in', 'a session that ended sends the person to sign-in at the next request')
await lapsed.close()

// Sign out ends the session.
await me.getByRole('button', { name: 'Sign out' }).first().click()
check(await seen(me, 'Sign in to your documents') && (await guest.request.get(`${base}/api/session`)).status() === 401, 'sign out ends the session')
await guest.close()

await browser.close()
console.log(failures.length ? `\n${failures.length} failed` : '\nall passed')
process.exit(failures.length ? 1 : 0)
