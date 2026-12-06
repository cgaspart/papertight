// After npm run build: node home-invoices.test.mjs
import assert from 'node:assert/strict'
import { globSync } from 'node:fs'
import { homedir } from 'node:os'
import { join } from 'node:path'
import { chromium } from 'playwright-core'

const executablePath = process.env.CHROMIUM ?? globSync(`${homedir()}/Library/Caches/ms-playwright/chromium_headless_shell-*/*/chrome-headless-shell`).at(-1)
const browser = await chromium.launch({ executablePath })
try {
  const page = await browser.newPage({ locale: 'en-GB', reducedMotion: 'reduce' })
  page.setDefaultTimeout(5000)
  // A page served without HTTPS (an in-app browser on a local address) and an old iPhone have no crypto.randomUUID:
  // no screen may need it. Who I am crashed on it at the first visit.
  await page.addInitScript(() => { delete Crypto.prototype.randomUUID })
  const person = { kind: 'person', name: 'Alex', aliases: [], identifiers: '', owned_by: null }
  let entities = [person]
  let fileType = null
  // Where the first file's reading stands: the server says `warming` until the test lets it be read.
  let stage = 'warming'
  let asked = null
  const steps = ['unboxing', 'first_glance', 'warming', 'deep_read', 'connecting', 'ready']
  await page.route('https://home.test/**', route => {
    const path = new URL(route.request().url()).pathname
    const company = entities.some(e => e.kind === 'company')
    const read = stage === 'ready'
    if (path === '/api/session') return route.fulfill({ json: { user: { id: 1, name: 'Alex', first_visit_done: true }, team: { id: 1 } } })
    if (path === '/api/usage') return route.fulfill({ json: { plan: 'free', held: 0, resets_at: '2026-12-01T00:00:00+00:00', documents: { used: 0, limit: null }, questions: { used: 0, limit: null } } })
    if (path === '/api/identity') {
      if (route.request().method() === 'PUT') entities = route.request().postDataJSON().entities
      return route.fulfill({ json: { entities, keys: [], conflicts: 0 } })
    }
    if (path === '/api/documents' && route.request().method() === 'POST') {
      assert.match(route.request().postData(), /filename="agreement.txt"/)
      fileType = 'contract'
      return route.fulfill({ json: { documents: [{ id: 1, created: true }] } })
    }
    if (path === '/api/documents' && !fileType) return route.fulfill({ json: { total: 0, read: 0, busy: false, documents: [] } })
    if (path === '/api/documents') return route.fulfill({ json: { total: 1, read: read ? 1 : 0, busy: !read, documents: [{
      id: 1, filename: fileType === 'invoice' ? 'client.pdf' : 'agreement.txt', type: read ? fileType : null, status: read ? 'done' : 'ocr', stage, steps, progress: null, stage_since: null,
      direction: company ? 'sent' : null, counterparty_name: read ? 'Client' : null, occurred_at: read ? '2026-11-01' : null, created_at: '2026-11-01',
      amount_gross: read && fileType === 'invoice' ? 85 : null, currency: read && fileType === 'invoice' ? 'EUR' : null,
    }] } })
    if (path === '/api/documents/1') return route.fulfill({ json: {
      document: { id: 1, filename: 'agreement.txt', mime: 'text/plain', status: 'done', is_pdf: false, stage: 'ready', steps, progress: null, stage_since: null },
      parent: null, children: [], linked: [], elements: [{ id: 1, page: 1, text: 'Sample service agreement' }], lines: [], directed: ['invoice', 'credit_note', 'quote', 'receipt', 'email'],
      records: [{ id: 5, type: 'contract', occurred_at: '2026-11-01', direction: null, amount_net: null, amount_tax: null, amount_gross: null, currency: null,
        fields: { summary: 'Service agreement, renewed every year.' }, counterparty: 2, counterparty_name: 'Client', counterparty_is_me: false, own_name: null,
        payment_status: null, paid_amount: 0, remaining_amount: null }],
    } })
    if (path === '/api/chat') {
      asked = route.request().postDataJSON().question
      return route.fulfill({ contentType: 'application/x-ndjson', body: JSON.stringify({ type: 'answer', text: 'Yes, every year.', cut: false, seconds: 1, element_documents: {}, document_names: {} }) + '\n' })
    }
    if (path === '/api/overview') return route.fulfill({ json: { since: '2025-12-01', statements: false, waiting: [], missing: [], changes_waiting: 0,
      // The date the contract sets: the first paper's card says it, and how far off it is.
      upcoming: read && fileType === 'contract' ? [{ id: 9, title: 'Notice deadline', description: null, value: null, predicate: 'notice_deadline', happens_at: '2027-06-03', source: 5, document_id: 1, who: 2, who_name: 'Client' }] : [],
      totals: company ? [{ currency: 'EUR', invoiced: 85, paid: 0 }] : [],
      months: Array.from({ length: 12 }, (_, i) => ({
        month: new Date(Date.UTC(2025, 11 + i)).toISOString().slice(0, 7), invoiced: i === 11 && company ? 85 : 0, paid: 0,
      })),
    } })
    return route.fulfill({ path: join('dist', route.request().isNavigationRequest() ? 'index.html' : path) })
  })
  await page.goto('https://home.test/home')
  // Nothing added yet: Home asks for one paper, and its sheet says what the papers will tell, as examples.
  await page.getByRole('heading', { name: 'Start with one paper, Alex.' }).waitFor()
  assert.equal(await page.getByText('Example', { exact: true }).count(), 3)
  assert.equal(await page.getByRole('listitem').filter({ hasText: 'A first paper' }).getAttribute('aria-current'), 'step')
  await page.getByRole('button', { name: 'FR', exact: true }).click()
  await page.getByRole('heading', { name: 'Commencez par un seul papier, Alex.' }).waitFor()
  await page.getByRole('button', { name: 'EN', exact: true }).click()
  const picker = page.waitForEvent('filechooser')
  await page.getByText('Choose a file', { exact: true }).click()
  await (await picker).setFiles({ name: 'agreement.txt', mimeType: 'text/plain', buffer: Buffer.from('Sample service agreement') })
  // While it is read, its card waits with the three things papertight looks for, still empty.
  await page.getByRole('heading', { name: 'papertight is reading your first paper.' }).waitFor()
  const card = page.getByRole('region', { name: 'agreement.txt' })
  for (const slot of ['What it is', 'Who it is with', 'What matters in it']) await card.getByText(slot, { exact: true }).waitFor()
  assert.equal(await card.getByRole('button', { name: /renew automatically/ }).count(), 0)
  // Read (the list is asked for again every 3 seconds): the card says what was found, then offers a question about it.
  stage = 'ready'
  await page.getByRole('heading', { name: 'Your first paper is read.' }).waitFor({ timeout: 8000 })
  await card.getByText('Service agreement, renewed every year.').waitFor()
  await card.getByRole('link', { name: 'Client' }).waitFor()
  await card.getByText('Notice deadline', { exact: true }).waitFor()
  await card.getByText('3 June 2027').waitFor()
  assert.equal(await page.getByRole('listitem').filter({ hasText: 'A first question' }).getAttribute('aria-current'), 'step')
  await card.getByRole('button', { name: /Does it renew automatically/ }).click()
  await page.waitForURL('**/chat')
  await page.getByText('Yes, every year.').waitFor()
  assert.equal(asked, 'About agreement.txt: Does it renew automatically, and how much notice do I need to give?')
  // Seen once: back on Home, it is the usual Home.
  await page.getByRole('link', { name: 'Home', exact: true }).first().click()
  await page.getByText(/document read\. Ask about any of them/).waitFor()
  assert.equal(await page.getByRole('heading', { name: 'Your first paper is read.' }).count(), 0)

  fileType = 'invoice'
  await page.reload()
  const empty = page.getByRole('region', { name: 'Invoices you sent' })
  await empty.getByText('December 2025 – November 2026').waitFor()
  assert.equal(await page.getByRole('heading', { name: 'Invoiced', exact: true }).count(), 0)
  await page.getByRole('button', { name: 'FR', exact: true }).click()
  await page.getByRole('region', { name: 'Vos factures émises' }).getByText('décembre 2025 – novembre 2026').waitFor()
  await page.getByRole('button', { name: 'EN', exact: true }).click()
  await empty.getByRole('link', { name: 'Who I am' }).click()
  await page.getByRole('button', { name: 'Add a company' }).click()
  await page.getByRole('textbox', { name: 'Name', exact: true }).fill('My business')
  await page.getByRole('button', { name: 'Save', exact: true }).click()
  await page.getByText('Saved', { exact: true }).waitFor()
  await page.getByRole('link', { name: 'Home', exact: true }).first().click()
  // The sums take the first column of Home's sheet. No statement is read yet, so the figure is what was invoiced.
  const sums = page.locator('main section', { has: page.getByRole('heading', { name: 'Invoiced', exact: true }) })
  await sums.getByText('€85.00').waitFor()
  await sums.getByText('since December 2025').waitFor()
  await page.getByRole('link', { name: /client.pdf Invoice you sent to Client/ }).waitFor()
  assert.equal(await empty.count(), 0)
  console.log('Passed the first minutes (invitation, reading, what was found, the first question) and the Home invoice dashboard.')
} finally {
  await browser.close()
}
