import assert from 'node:assert/strict'
import test from 'node:test'

import { decodeHtmlEntities, parseElementContent } from './src/lib/tables.ts'

test('decodes numeric hex, decimal, and named HTML entities in a single pass', () => {
  assert.equal(decodeHtmlEntities("Prix d&#x27;entr&eacute;e &amp; l&#39;offre &lt; 10 &euro;"), "Prix d'entrée & l'offre < 10 €")
  assert.equal(decodeHtmlEntities('&amp;lt;script&amp;gt;'), '&lt;script&gt;')
  assert.equal(decodeHtmlEntities('R&D; &unknown; &#99999999;'), 'R&D; &unknown; &#99999999;')
})

test('parses OCR HTML table with entities and promotes clean header row', () => {
  const html =
    '<table><tr><td>Acteur</td><td>Prix d&#x27;entrée</td><td>Autres formules</td></tr>' +
    '<tr><td>Freebe</td><td>12,50 € TTC/mois</td><td>Prix selon le statut</td></tr>' +
    '<tr><td>Dext</td><td>Offre gratuite</td><td>Selon l&#x27;offre jusqu&#x27;au 31/01/2027</td></tr></table>'
  const parts = parseElementContent(html, 'table')
  assert.equal(parts.length, 1)
  assert.equal(parts[0].type, 'table')
  const { head, body } = parts[0].table
  assert.equal(head.length, 1)
  assert.deepEqual(head[0].cells.map((c) => c.text), ['Acteur', "Prix d'entrée", 'Autres formules'])
  assert.equal(body.length, 2)
  assert.deepEqual(body[0].cells.map((c) => c.text), ['Freebe', '12,50 € TTC/mois', 'Prix selon le statut'])
  assert.equal(body[1].cells[2].text, "Selon l'offre jusqu'au 31/01/2027")
})

test('does not promote key-value invoice totals or continuation bank rows to header', () => {
  const totals =
    '<table><tr><td>Total HT</td><td>1 000,00 €</td></tr>' +
    '<tr><td>TVA 20%</td><td>200,00 €</td></tr>' +
    '<tr><td>Total TTC</td><td>1 200,00 €</td></tr></table>'
  const [totalsPart] = parseElementContent(totals, 'table')
  assert.equal(totalsPart.type, 'table')
  assert.equal(totalsPart.table.head.length, 0)
  assert.equal(totalsPart.table.body.length, 3)

  const continuation =
    '<table><tr><td>03/10/2026</td><td>VIR ACME</td><td>-450,00 €</td></tr>' +
    '<tr><td>04/10/2026</td><td>CB ORANGE</td><td>-59,90 €</td></tr></table>'
  const [contPart] = parseElementContent(continuation, 'table')
  assert.equal(contPart.type, 'table')
  assert.equal(contPart.table.head.length, 0)
  assert.equal(contPart.table.body.length, 2)

  const infoBlock =
    '<table><tr><td>Client</td><td>Acme SAS</td></tr>' +
    '<tr><td>Adresse</td><td>12 rue de la Paix</td></tr>' +
    '<tr><td>SIREN</td><td>123 456 789</td></tr></table>'
  const [infoPart] = parseElementContent(infoBlock, 'table')
  assert.equal(infoPart.type, 'table')
  assert.equal(infoPart.table.head.length, 0)
  assert.equal(infoPart.table.body.length, 3)
})

test('handles PaddleOCR wrapper, colspan, rowspan, explicit thead/tfoot, caption, and line breaks', () => {
  const html =
    '<html><body><table><caption>Tarifs</caption>' +
    '<thead><tr><th colspan="2">Offre</th><th align="right">Prix</th></tr></thead>' +
    '<tbody><tr><td rowspan="2">Pro</td><td>Mensuel<br/>sans engagement</td><td align="right">19 €</td></tr>' +
    '<tr><td>Annuel</td><td align="right">17 €</td></tr></tbody>' +
    '<tfoot><tr><td colspan="2">Total</td><td align="right">36 €</td></tr></tfoot>' +
    '</table></body></html>'
  const parts = parseElementContent(html, 'table')
  assert.equal(parts.length, 1)
  assert.equal(parts[0].type, 'table')
  const { caption, head, body, foot } = parts[0].table
  assert.equal(caption, 'Tarifs')
  assert.equal(head[0].cells[0].colSpan, 2)
  assert.equal(head[0].cells[1].align, 'right')
  assert.equal(body[0].cells[0].rowSpan, 2)
  assert.equal(body[0].cells[1].text, 'Mensuel\nsans engagement')
  assert.equal(foot[0].cells[0].colSpan, 2)
})

test('strips script/style/event payloads and keeps unescaped less-than comparisons safe', () => {
  const html =
    '<table><tr><td onclick="alert(1)"><script>alert(1)</script><style>body{}</style>' +
    '<img src=x onerror=alert(1)>Prix < 50 €</td><td>Safe</td></tr></table>'
  const [part] = parseElementContent(html, 'table')
  assert.equal(part.type, 'table')
  assert.equal(part.table.body[0].cells[0].text, 'Prix < 50 €')
  assert.equal(part.table.body[0].cells[1].text, 'Safe')
})

test('preserves surrounding text and tolerates truncated OCR table markup', () => {
  const html = 'Comparatif\n<table><tr><td>A</td><td>B</td><td>C</td></tr><tr><td>1</td><td>2</td><td>3'
  const parts = parseElementContent(html, 'paragraph')
  assert.equal(parts.length, 2)
  assert.deepEqual(parts[0], { type: 'text', text: 'Comparatif' })
  assert.equal(parts[1].type, 'table')
  assert.deepEqual(parts[1].table.body[0].cells.map((c) => c.text), ['1', '2', '3'])
})

test('keeps non-table HTML text literal', () => {
  assert.deepEqual(parseElementContent('<b>hi</b>', 'paragraph'), [{ type: 'text', text: '<b>hi</b>' }])
  assert.deepEqual(parseElementContent('Use <table> in HTML.', 'paragraph'), [{ type: 'text', text: 'Use <table> in HTML.' }])
})

test('parses Docling Markdown pipe tables and headerless Markdown tables', () => {
  const md = [
    '| Désignation           | Qté |   Total HT |',
    '| :---                  | :-: |       ---: |',
    '| Maintenance mensuelle |   1 |   500,00 € |',
    '| A \\| B                |   2 |   100,00 € |',
  ].join('\n')
  const [part] = parseElementContent(md, 'table')
  assert.equal(part.type, 'table')
  assert.deepEqual(part.table.head[0].cells.map((c) => [c.text, c.align]), [
    ['Désignation', 'left'],
    ['Qté', 'center'],
    ['Total HT', 'right'],
  ])
  assert.deepEqual(part.table.body[1].cells.map((c) => c.text), ['A | B', '2', '100,00 €'])

  const headerless = '| | |\n| --- | --- |\n| Total HT | 100 € |'
  const [hPart] = parseElementContent(headerless, 'table')
  assert.equal(hPart.type, 'table')
  assert.equal(hPart.table.head.length, 0)
  assert.deepEqual(hPart.table.body[0].cells.map((c) => c.text), ['Total HT', '100 €'])
})

test('parses Docling coordinate-rebuilt plain pipe tables only when kind is table', () => {
  const plain = 'Ref | Date | Counterparty | Amount\n1001 | 2026-08-07 | Client Alpha | 4 200.00'
  const [asTable] = parseElementContent(plain, 'table')
  assert.equal(asTable.type, 'table')
  assert.deepEqual(asTable.table.head[0].cells.map((c) => c.text), ['Ref', 'Date', 'Counterparty', 'Amount'])
  assert.deepEqual(asTable.table.body[0].cells.map((c) => c.text), ['1001', '2026-08-07', 'Client Alpha', '4 200.00'])

  assert.deepEqual(parseElementContent(plain, 'paragraph'), [{ type: 'text', text: plain }])
})

test('never splits a th rowspan across thead and tbody', () => {
  const html = '<table><tr><th rowspan="2">Item</th><th>Price</th></tr><tr><td>100</td></tr></table>'
  const parts = parseElementContent(html, 'table')
  const tbl = parts.find((p) => p.type === 'table')
  assert.ok(tbl)
  assert.equal(tbl.table.head.length, 0)
  assert.equal(tbl.table.body.length, 2)
})

test('scans script and style as raw text so inner quotes never swallow tables', () => {
  const html = `<script>var s = "<a title='";</script><style>.x::after { content: "'"; }</style><table><tr><th>K</th><th>V</th></tr><tr><td>A</td><td>42</td></tr></table>`
  const parts = parseElementContent(html, 'table')
  const tbl = parts.find((p) => p.type === 'table')
  assert.ok(tbl)
  assert.equal(tbl.table.body[0].cells[1].text, '42')
  assert.equal(JSON.stringify(tbl).includes('var s'), false)
})

test('value cell check requires a digit and stays linear on long punctuation runs', () => {
  const dots = '.'.repeat(5000)
  const html = `<table><tr><td>Label</td><td>Amount</td></tr><tr><td>Row 1</td><td>${dots}</td></tr><tr><td>Row 2</td><td>${dots}</td></tr></table>`
  const parts = parseElementContent(html, 'table')
  const tbl = parts.find((p) => p.type === 'table')
  assert.ok(tbl)
  // Punctuation-only second column is not numeric, so a 2-column table is not promoted to a header.
  assert.equal(tbl.table.head.length, 0)
})
