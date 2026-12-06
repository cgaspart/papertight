// After npm run build: node chat-sources.test.mjs
// With many cited sources, the Sources panel beside Chat scrolls its list so the preview and Open button keep their room.
import assert from 'node:assert/strict'
import { globSync } from 'node:fs'
import { homedir } from 'node:os'
import { join } from 'node:path'
import { chromium } from 'playwright-core'

const executablePath = process.env.CHROMIUM ?? globSync(`${homedir()}/Library/Caches/ms-playwright/chromium_headless_shell-*/*/chrome-headless-shell`).at(-1)
const browser = await chromium.launch({ executablePath })

const steps = ['unboxing', 'first_glance', 'warming', 'deep_read', 'connecting', 'ready']
const TOTAL = 14

async function runCase({ viewport, mode, screenshotPath }) {
  const page = await browser.newPage({ viewport, locale: 'fr-FR', reducedMotion: 'reduce' })
  page.setDefaultTimeout(5000)
  const errors = []
  page.on('pageerror', (error) => errors.push(String(error)))

  const docs = Array.from({ length: TOTAL }, (_, i) => {
    const id = i + 1
    const isPdf = !mode.startsWith('csv')
    const filename = i < 8
      ? `RELEVE_DE_COMPTE_2026-0${id}.${isPdf ? 'pdf' : 'csv'}`
      : `statement-26.0${i - 1}.01-26.0${i - 1}.30.${isPdf ? 'pdf' : 'csv'}`
    return {
      id,
      filename,
      type: 'bank_statement',
      status: 'done',
      stage: 'ready',
      steps,
      progress: null,
      stage_since: null,
      is_pdf: isPdf,
      mime: isPdf ? 'application/pdf' : 'text/csv',
      direction: null,
      counterparty_name: 'Shine',
      occurred_at: '2026-02-28',
      created_at: '2026-03-01',
      amount_gross: null,
      currency: null,
    }
  })

  await page.route('https://chat.test/**', (route) => {
    const url = new URL(route.request().url())
    const path = url.pathname
    if (path === '/api/session') return route.fulfill({ json: { user: { id: 1, name: 'Camille', first_visit_done: true }, team: { id: 1 } } })
    if (path === '/api/usage') return route.fulfill({ json: { plan: 'free', held: 0, resets_at: '2026-12-01T00:00:00+00:00', documents: { used: TOTAL, limit: null }, questions: { used: 1, limit: null } } })
    if (path === '/api/identity') return route.fulfill({ json: { entities: [{ kind: 'person', name: 'Camille', aliases: [], identifiers: '', owned_by: null }], keys: [], conflicts: 0 } })
    if (path === '/api/documents') return route.fulfill({ json: { total: TOTAL, read: TOTAL, busy: false, documents: docs } })
    if (path === '/api/overview') return route.fulfill({ json: { since: '2025-12-01', statements: false, waiting: [], missing: [], changes_waiting: 0, upcoming: [], totals: [], months: [] } })
    if (path === '/api/exports') return route.fulfill({ json: { files: [] } })
    if (path.startsWith('/api/telemetry/')) return route.fulfill({ status: 204, body: '' })

    const fileMatch = /^\/api\/files\/(\d+)$/.exec(path)
    if (fileMatch) {
      return route.fulfill({
        status: 200,
        contentType: 'text/html',
        body: `<!doctype html><html><body style="margin:0;padding:16px;font-family:sans-serif;background:#fff"><h3>Document #${fileMatch[1]}</h3><p>Releve d'operations</p></body></html>`,
      })
    }

    const docMatch = /^\/api\/documents\/(\d+)$/.exec(path)
    if (docMatch) {
      const id = Number(docMatch[1])
      const doc = docs[id - 1]
      const elements = mode === 'pdf-passages' || mode === 'csv-passages'
        ? Array.from({ length: 6 }, (_, k) => ({
            id: id * 100 + k + 1,
            page: doc.is_pdf ? k + 1 : null,
            kind: 'paragraph',
            text: `Passage ${k + 1} from ${doc.filename}: virements mensuels et operations bancaires detaillees pour verification comptable.`,
          }))
        : []
      return route.fulfill({
        json: {
          document: doc,
          parent: null,
          children: [],
          linked: [],
          elements,
          lines: [],
          directed: ['invoice', 'credit_note', 'quote', 'receipt', 'email'],
          records: [],
        },
      })
    }

    if (path === '/api/chat') {
      const withPassages = mode === 'pdf-passages' || mode === 'csv-passages'
      const document_names = Object.fromEntries(docs.map((d) => [d.id, d.filename]))
      const cited_documents = withPassages ? [] : docs.map((d) => d.id)
      const cited_elements = withPassages ? docs.flatMap((d) => Array.from({ length: 6 }, (_, k) => d.id * 100 + k + 1)) : []
      const element_documents = withPassages
        ? Object.fromEntries(docs.flatMap((d) => Array.from({ length: 6 }, (_, k) => [d.id * 100 + k + 1, d.id])))
        : {}
      const refs = docs.map((d) => (
        withPassages
          ? Array.from({ length: 6 }, (_, k) => `[e${d.id * 100 + k + 1}]`).join(' ')
          : `[d${d.id}]`
      )).join(' ')
      const answer = {
        type: 'answer',
        text: `Voici vos ${TOTAL} releves bancaires ${refs}.`,
        cut: false,
        seconds: 2,
        cited_documents,
        cited_elements,
        element_documents,
        document_names,
      }
      return route.fulfill({ contentType: 'application/x-ndjson', body: JSON.stringify(answer) + '\n' })
    }

    return route.fulfill({ path: join('dist', route.request().isNavigationRequest() ? 'index.html' : path) })
  })

  await page.goto('https://chat.test/chat')
  await page.getByRole('textbox').fill('Liste mes releves bancaires')
  await page.keyboard.press('Enter')

  const aside = page.getByRole('complementary', { name: 'Sources' })
  await aside.getByRole('button').first().waitFor()
  if (mode === 'pdf-whole' || mode === 'pdf-passages') {
    await aside.locator('iframe').waitFor()
  }
  if (mode === 'pdf-passages' || mode === 'csv-passages') {
    await aside.locator('ul li').first().waitFor()
  }
  // Wait a frame for layout and effects to settle.
  await page.waitForTimeout(100)

  const metrics = await aside.evaluate((el) => {
    const asideRect = el.getBoundingClientRect()
    const ol = el.querySelector('ol')
    const ul = el.querySelector('ul')
    const iframe = el.querySelector('iframe')
    const openLink = el.querySelector('a')
    return {
      aside: { top: asideRect.top, bottom: asideRect.bottom, height: asideRect.height },
      ol: ol ? {
        height: ol.getBoundingClientRect().height,
        scrollHeight: ol.scrollHeight,
        clientHeight: ol.clientHeight,
        scrollTop: ol.scrollTop,
      } : null,
      ul: ul ? {
        height: ul.getBoundingClientRect().height,
        scrollHeight: ul.scrollHeight,
        clientHeight: ul.clientHeight,
      } : null,
      iframe: iframe ? {
        height: iframe.getBoundingClientRect().height,
        bottom: iframe.getBoundingClientRect().bottom,
      } : null,
      openLink: openLink ? {
        top: openLink.getBoundingClientRect().top,
        bottom: openLink.getBoundingClientRect().bottom,
      } : null,
    }
  })

  assert.equal(errors.length, 0, `unexpected page errors: ${errors.join('; ')}`)
  assert.equal(await aside.getByRole('button').count(), TOTAL, 'all 14 sources are listed')
  assert.ok(await aside.getByRole('heading', { name: `Sources ${TOTAL}` }).isVisible(), 'heading shows the source count')
  assert.ok(metrics.openLink.bottom <= metrics.aside.bottom + 1, `Open link stays inside panel (${metrics.openLink.bottom} <= ${metrics.aside.bottom})`)

  if (mode === 'pdf-whole') {
    assert.ok(metrics.ol.scrollHeight > metrics.ol.clientHeight, 'sources list scrolls when 14 documents are cited')
    const minIframe = viewport.height >= 900 ? 350 : 250
    assert.ok(metrics.iframe.height >= minIframe, `PDF preview keeps ample height (${metrics.iframe.height} >= ${minIframe})`)
  }
  if (mode === 'pdf-passages') {
    assert.ok(metrics.ol.scrollHeight > metrics.ol.clientHeight, 'sources list scrolls with passages')
    assert.ok(metrics.ul.scrollHeight > metrics.ul.clientHeight, 'passages list scrolls')
    const minIframe = viewport.height >= 900 ? 250 : 180
    assert.ok(metrics.iframe.height >= minIframe, `PDF preview stays readable even with many sources and passages (${metrics.iframe.height} >= ${minIframe})`)
  }
  if (mode === 'csv') {
    assert.equal(metrics.iframe, null, 'non-previewable document has no iframe')
    assert.ok(metrics.ol.height > metrics.aside.height * 0.6, `sources list uses panel room when there is no preview (${metrics.ol.height})`)
  }
  if (mode === 'csv-passages') {
    assert.equal(metrics.iframe, null, 'non-previewable document has no iframe')
    assert.ok(metrics.ul.height > metrics.aside.height * 0.35, `passages list uses remaining room when there is no preview (${metrics.ul.height})`)
  }

  // Clicking the 14th inline citation in the answer brings source #14 into view inside the scrollable <ol>.
  const lastLink = page.locator(`article a[href^="/documents/${TOTAL}"]`).first()
  await lastLink.click()
  await page.waitForTimeout(100)
  const visible = await aside.evaluate(() => {
    const ol = document.querySelector('aside[aria-label="Sources"] ol')
    const active = ol.querySelector('[aria-pressed="true"]')
    const box = ol.getBoundingClientRect()
    const item = active.getBoundingClientRect()
    return {
      inView: item.top >= box.top - 1 && item.bottom <= box.bottom + 1,
      scrollTop: ol.scrollTop,
      text: active.textContent,
    }
  })
  assert.ok(visible.inView, `clicking citation #${TOTAL} scrolls the active source into view (scrollTop=${visible.scrollTop})`)
  assert.match(visible.text, new RegExp(`^${TOTAL}`))

  if (screenshotPath) {
    // Switch back to #2 like the user's screenshot before capturing.
    await page.locator('article a[href^="/documents/2"]').first().click()
    await page.waitForTimeout(100)
    await aside.screenshot({ path: screenshotPath })
  }

  await page.close()
  return metrics
}

try {
  const shot = process.env.SHOT_PATH || undefined
  const m900 = await runCase({ viewport: { width: 1440, height: 900 }, mode: 'pdf-whole', screenshotPath: shot })
  const m720 = await runCase({ viewport: { width: 1280, height: 720 }, mode: 'pdf-whole' })
  const mPassages900 = await runCase({ viewport: { width: 1440, height: 900 }, mode: 'pdf-passages' })
  const mPassages720 = await runCase({ viewport: { width: 1280, height: 720 }, mode: 'pdf-passages' })
  const mCsv = await runCase({ viewport: { width: 1440, height: 900 }, mode: 'csv' })
  const mCsvPassages = await runCase({ viewport: { width: 1440, height: 900 }, mode: 'csv-passages' })
  console.log('Passed chat sources layout checks.', {
    pdf900: { ol: Math.round(m900.ol.height), iframe: Math.round(m900.iframe.height) },
    pdf720: { ol: Math.round(m720.ol.height), iframe: Math.round(m720.iframe.height) },
    passages900: { ol: Math.round(mPassages900.ol.height), ul: Math.round(mPassages900.ul.height), iframe: Math.round(mPassages900.iframe.height) },
    passages720: { ol: Math.round(mPassages720.ol.height), ul: Math.round(mPassages720.ul.height), iframe: Math.round(mPassages720.iframe.height) },
    csv900: { ol: Math.round(mCsv.ol.height) },
    csvPassages900: { ol: Math.round(mCsvPassages.ol.height), ul: Math.round(mCsvPassages.ul.height) },
  })
} finally {
  await browser.close()
}
