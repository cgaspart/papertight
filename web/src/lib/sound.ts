// The sounds of the demo's throw (screens/Toss.tsx), made in the browser as they play: no sound files. Nothing plays
// before the visitor's first throw (a browser lets a page sound only after a tap or a key), and nothing at all once
// they turn it off, which the page remembers.

const KEY = 'papertight.toss.sound'

let on = (() => {
  try {
    return localStorage.getItem(KEY) !== 'off'
  } catch {
    return true // nothing can be kept here: sound on, until turned off
  }
})()
let ctx: AudioContext | null = null
let noise: AudioBuffer | null = null

export const soundOn = () => on

/** Sound on or off, and remembered. */
export function setSound(yes: boolean) {
  on = yes
  try {
    localStorage.setItem(KEY, yes ? 'on' : 'off')
  } catch {
    // nothing can be kept here: the choice lasts as long as the page
  }
}

/** The audio, made the first time it is needed, and woken if the browser put it to sleep. Null while sound is off. */
function audio(): AudioContext | null {
  if (!on || typeof AudioContext === 'undefined') return null
  if (!ctx) {
    ctx = new AudioContext()
    noise = ctx.createBuffer(1, ctx.sampleRate, ctx.sampleRate)
    const data = noise.getChannelData(0)
    for (let i = 0; i < data.length; i++) data[i] = Math.random() * 2 - 1
  }
  if (ctx.state === 'suspended') void ctx.resume()
  return ctx
}

/** How loud `node` is over time: up to `peak` in `attack` seconds from `at`, then down to nothing by `at + length`. */
function swell(c: AudioContext, at: number, peak: number, attack: number, length: number) {
  const gain = c.createGain()
  gain.gain.setValueAtTime(0.0001, at)
  gain.gain.exponentialRampToValueAtTime(peak, at + attack)
  gain.gain.exponentialRampToValueAtTime(0.0001, at + length)
  gain.connect(c.destination)
  return gain
}

/** A tone sliding from one pitch to another. */
function tone(c: AudioContext, { at = 0, from, to, length, peak, type = 'sine' }: { at?: number; from: number; to: number; length: number; peak: number; type?: OscillatorType }) {
  const when = c.currentTime + at
  const osc = c.createOscillator()
  osc.type = type
  osc.frequency.setValueAtTime(from, when)
  osc.frequency.exponentialRampToValueAtTime(to, when + length)
  osc.connect(swell(c, when, peak, 0.008, length))
  osc.start(when)
  osc.stop(when + length + 0.02)
}

/** A burst of hiss through a filter whose middle slides from one pitch to another. */
function hiss(c: AudioContext, { at = 0, from, to, length, peak, kind = 'bandpass', q = 1 }: { at?: number; from: number; to: number; length: number; peak: number; kind?: BiquadFilterType; q?: number }) {
  const when = c.currentTime + at
  const source = c.createBufferSource()
  source.buffer = noise
  const filter = c.createBiquadFilter()
  filter.type = kind
  filter.Q.value = q
  filter.frequency.setValueAtTime(from, when)
  filter.frequency.exponentialRampToValueAtTime(to, when + length)
  source.connect(filter).connect(swell(c, when, peak, Math.min(0.04, length / 3), length))
  source.start(when, Math.random() * 0.5)
  source.stop(when + length + 0.02)
}

/** A file leaves the hand: air, rising with the speed of the throw (0 to 1). */
export function whoosh(speed: number) {
  const c = audio()
  if (c) hiss(c, { from: 500, to: 1600 + 1600 * speed, length: 0.28, peak: 0.12 + 0.2 * speed, q: 0.9 })
}

/** The bubble swallows a file. */
export function gulp() {
  const c = audio()
  if (!c) return
  tone(c, { from: 620, to: 150, length: 0.16, peak: 0.35, type: 'triangle' })
  tone(c, { at: 0.09, from: 420, to: 110, length: 0.14, peak: 0.2, type: 'triangle' })
}

/** The bubble, poked. */
export function boop() {
  const c = audio()
  if (c) tone(c, { from: 300, to: 520, length: 0.12, peak: 0.18 })
}

/** A step of the reading: a short blip, higher at each step (0, 1, 2). */
export function blip(step: number) {
  const c = audio()
  if (c) tone(c, { from: 700 * 1.26 ** step, to: 720 * 1.26 ** step, length: 0.06, peak: 0.08 })
}

/** A throw that went wide, falling. */
export function womp() {
  const c = audio()
  if (!c) return
  tone(c, { from: 260, to: 70, length: 0.42, peak: 0.16, type: 'sawtooth' })
  tone(c, { at: 0.02, from: 180, to: 60, length: 0.4, peak: 0.18 })
}

/** A till printing `lines` lines over `seconds`. */
export function print(lines: number, seconds: number) {
  const c = audio()
  if (!c) return
  for (let i = 0; i < lines; i++) hiss(c, { at: (i * seconds) / lines, from: 3200 + (i % 2) * 600, to: 2600, length: 0.045, peak: 0.07, kind: 'highpass', q: 0.7 })
}

/** A rubber stamp coming down, `at` seconds from now. */
export function thump(at: number) {
  const c = audio()
  if (!c) return
  tone(c, { at, from: 150, to: 45, length: 0.2, peak: 0.55 })
  hiss(c, { at, from: 900, to: 300, length: 0.07, peak: 0.25, kind: 'lowpass' })
}
