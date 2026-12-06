import assert from 'node:assert/strict'
import test from 'node:test'

import { cells, parseBlocks, parseInline } from './src/lib/markdown.ts'

test('reads a table with its alignment, cell pipes and citations', () => {
  const md = '| Date | Supplier | Amount |\n|:---|---|---:|\n| 3 Jan | EDF [1](/documents/4#e9) | 120,00 € |\n| 9 Jan | A \\| B | 8 € |'
  const [table] = parseBlocks(md)
  assert.equal(table.type, 'table')
  assert.deepEqual(table.head, ['Date', 'Supplier', 'Amount'])
  assert.deepEqual(table.align, ['left', undefined, 'right'])
  assert.deepEqual(table.rows, [['3 Jan', 'EDF [1](/documents/4#e9)', '120,00 €'], ['9 Jan', 'A | B', '8 €']])
})

test('a lone row without a divider stays text once the answer is done', () => {
  assert.deepEqual(parseBlocks('| not a table |').map((b) => b.type), ['p'])
})

test('while streaming, a head row whose divider has not arrived is already a table', () => {
  assert.equal(parseBlocks('Here:\n\n| Date | Amount |', false)[1].type, 'table')
  assert.equal(parseBlocks('Here:\n\n| Date | Amount |\n|---', false)[1].type, 'table')
})

test('rules, deeper headings and nested lists', () => {
  const blocks = parseBlocks('#### Small\n\n---\n\n- a\n  - b\n- c\n\n***')
  assert.deepEqual(blocks.map((b) => b.type), ['h', 'hr', 'ul', 'hr'])
  assert.equal(blocks[0].level, 4)
  assert.deepEqual(blocks[2].items, ['a', 'b', 'c'])
  assert.deepEqual(blocks[2].depths, [0, 1, 0])
})

test('a table ends a paragraph and a paragraph after it is its own', () => {
  const blocks = parseBlocks('Totals\n| a | b |\n|---|---|\n| 1 | 2 |\nDone.')
  assert.deepEqual(blocks.map((b) => b.type), ['p', 'table', 'p'])
})

test('strikethrough, bold and italic inline', () => {
  assert.deepEqual(parseInline('~~old~~ **new** *now*', true).map((n) => n.type), ['del', 'text', 'strong', 'text', 'em'])
  assert.deepEqual(cells('|a|b|'), ['a', 'b'])
})

test('blocks protocol-relative and unsafe link hrefs while keeping safe URLs', () => {
  for (const bad of ['//evil.com/phish', '/\\evil.com/phish', 'javascript:alert(1)', 'data:text/html,x', 'vbscript:msgbox(1)']) {
    const out = parseInline(`[click](${bad})`, true)
    assert.equal(out.some((n) => n.type === 'link' && n.href !== undefined), false, `unsafe href accepted: ${bad}`)
  }
  for (const good of ['https://example.test/docs', 'http://localhost:8000', 'mailto:hi@example.test', '/documents/1#e2', '#top']) {
    const out = parseInline(`[ok](${good})`, true)
    assert.equal(out.some((n) => n.type === 'link' && n.href === good), true, `valid href rejected: ${good}`)
  }
})

test('cells handles escaped backslashes before pipes and escaped pipes', () => {
  assert.deepEqual(cells('| a \\\\| b |'), ['a \\\\', 'b'])
  assert.deepEqual(cells('| a \\| b | c |'), ['a | b', 'c'])
  assert.deepEqual(cells('| a | b \\|'), ['a', 'b |'])
})
