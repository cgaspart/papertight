import assert from 'node:assert/strict'
import test from 'node:test'

import { copy } from './src/lib/copy.ts'
import { correctionSummary, factCopy, fieldValue, firstName, predicateLabel, proposalLinkLabel, proposalNote, proposalTitle } from './src/lib/words.ts'

test('localizes correction proposal titles, notes, links, and predicates in EN and FR', () => {
  assert.equal(proposalTitle({ kind: 'retract_fact', title: 'Retract fact on Dext' }, copy.en), 'Retract fact on Dext')
  assert.equal(proposalTitle({ kind: 'retract_fact', title: 'Retract fact on Dext' }, copy.fr), 'Retirer un fait sur Dext')
  assert.equal(proposalTitle({ kind: 'state_fact', title: 'Add fact on Dext' }, copy.fr), 'Ajouter un fait sur Dext')
  assert.equal(proposalTitle({ kind: 'correct_record', title: 'Correct quote on Quote, kitchen rewiring.pdf' }, copy.en), 'Correct quote on Quote, kitchen rewiring.pdf')
  assert.equal(proposalTitle({ kind: 'correct_record', title: 'Correct invoice on facture-117.pdf' }, copy.fr), 'Corriger la facture sur facture-117.pdf')
  assert.equal(proposalTitle({ kind: 'correct_record', title: 'Correct credit_note on avoir.pdf' }, copy.fr), 'Corriger l’avoir sur avoir.pdf')
  assert.equal(proposalTitle({ kind: 'merge_entities', title: 'Merge Acme into Acme SAS' }, copy.fr), 'Fusionner Acme dans Acme SAS')

  assert.equal(predicateLabel('notice_deadline', copy.fr), 'Date limite de préavis')
  assert.equal(predicateLabel('notice_deadline', copy.en), 'Notice deadline')

  assert.equal(proposalNote({ kind: 'retract_fact', note: 'Will be removed from facts and current_facts.' }, copy.fr), 'papertight ne s’en servira plus.')
  assert.equal(proposalNote({ kind: 'state_fact', note: 'Appends a new fact to the timeline.' }, copy.fr), 'Ajoute un nouveau fait à l’historique.')
  assert.equal(
    proposalNote({ kind: 'merge_entities', note: '2 record(s), 1 fact(s), and 0 link(s) will move to Acme SAS.' }, copy.fr),
    '2 enregistrements, 1 fait et 0 liens seront rattachés à Acme SAS.',
  )
  assert.equal(proposalLinkLabel('document d19', copy.fr), 'Document n°\u00a019')
  assert.equal(proposalLinkLabel('Dext', copy.fr), 'Dext')
})

test('localizes correction ledger summaries and bare-date fact fallbacks', () => {
  assert.equal(
    correctionSummary('Retract on Dext: notice_deadline = Option until 31/01/2027', copy.fr, 'fr'),
    'Retrait sur Dext\u00a0: Date limite de préavis = Option until 31/01/2027',
  )
  assert.equal(correctionSummary('Remove Dext', copy.fr, 'fr'), 'Retirer Dext')
  assert.equal(correctionSummary('Merge A → B', copy.fr, 'fr'), 'Fusionner A → B')
  assert.deepEqual(
    factCopy({ predicate: 'warranty_ends', title: null, description: null, value: '2029-05-12' }, copy.fr),
    { title: 'Fin de garantie', description: null },
  )
})

test('calls people by their first name, and an address by what comes before the @', () => {
  assert.equal(firstName('Ana Morel'), 'Ana')
  assert.equal(firstName('  Jean-Luc   de la Tour '), 'Jean-Luc')
  assert.equal(firstName('Alex'), 'Alex')
  assert.equal(firstName('alex@example.com'), 'alex')
})

test('writes a correction\'s amounts and days as the rest of the app does, and other values as they came', () => {
  const summary = 'Record (doc:7#invoice:1): amount_gross=1230.00, occurred_at=2026-09-02T00:00:00+00:00, direction=sent'
  assert.equal(correctionSummary(summary, copy.en, 'en'), 'Changed: total 1,230.00, date 2 September 2026, sent or received sent')
  const normSpace = (s) => s.replace(/\u202f/g, '\u00a0')
  assert.equal(
    normSpace(correctionSummary(`${summary}, currency=EUR`, copy.fr, 'fr')),
    normSpace('Modifié\u00a0: total ttc 1\u202f230,00\u00a0€, date 2 septembre 2026, envoyé ou reçu sent, devise EUR'),
  )
  assert.equal(correctionSummary('Record (doc:7#invoice:1): amount_tax=-', copy.en, 'en'), 'Changed: tax -')
  // A card's rows (Chat, and the replies waiting on Corrections).
  assert.equal(fieldValue('amount_gross', '2,208.00 EUR', 'en'), '€2,208.00')
  assert.equal(normSpace(fieldValue('amount_gross', '2,208.00 EUR', 'fr')), normSpace('2\u202f208,00\u00a0€'))
  assert.equal(fieldValue('occurred_at', '2026-09-02', 'fr'), '2 septembre 2026')
  assert.equal(fieldValue('counterparty', 'Mme Lefèvre', 'en'), 'Mme Lefèvre')
  assert.equal(fieldValue('value', '1230.00', 'en'), '1230.00')
})

test('the French pricing words keep their non-breaking spaces before € : ; ? ! and units', () => {
  const p = copy.fr.landing.pricing
  for (const words of [p.price, p.was, p.yearly, p.ledeAll, copy.fr.plan.offer, copy.fr.plan.offerPlans, ...p.foundingLines, ...copy.fr.account.billing.essentialLines, ...copy.fr.account.billing.proLines]) {
    assert.doesNotMatch(words, / [€:;?!%]| Go\b/, words)
  }
})
