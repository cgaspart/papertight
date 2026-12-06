// The moment files are added: while files are dragged over the window a drop screen covers it, the bubble swallows
// them when they are let go, then flies to a tray in the corner that fills as they are sent.
import { Check, X } from 'lucide-react'
import { motion, AnimatePresence, useSpring } from 'motion/react'
import { useEffect, useState, type DragEvent as ReactDragEvent } from 'react'

import { AnimatedCounter } from '@/components/ui/animated-counter'
import { useI18n } from '@/lib/i18n'
import { useStore, type Upload } from '@/store'

import { Bubble, iconFor } from './parts'

const BUBBLE = 176
// Text or a link dragged inside the page is not a file, and gets no drop screen.
const carriesFiles = (e: DragEvent | ReactDragEvent) => !!e.dataTransfer?.types.includes('Files')

export function Uploads() {
  const { addFiles, upload } = useStore()
  const { t } = useI18n()
  // How many files are dragged over the window (0 when the browser does not say), null when none are.
  const [dragging, setDragging] = useState<number | null>(null)
  // Where they were let go, from the middle of the window, and their names: the chips that fly into the bubble.
  const [dropped, setDropped] = useState<{ x: number; y: number; names: string[] } | null>(null)
  const [near, setNear] = useState(false)
  // The bubble leans toward the pointer, on a spring.
  const leanX = useSpring(0, { stiffness: 160, damping: 16 })
  const leanY = useSpring(0, { stiffness: 160, damping: 16 })

  useEffect(() => {
    const enter = (e: DragEvent) => { if (carriesFiles(e)) setDragging(e.dataTransfer!.items.length) }
    // Without this, a file let go before the drop screen is up would be opened by the browser in place of the app.
    const hold = (e: DragEvent) => { if (carriesFiles(e)) e.preventDefault() }
    window.addEventListener('dragenter', enter)
    window.addEventListener('dragover', hold)
    window.addEventListener('drop', hold)
    return () => {
      window.removeEventListener('dragenter', enter)
      window.removeEventListener('dragover', hold)
      window.removeEventListener('drop', hold)
    }
  }, [])

  const fromMiddle = (e: ReactDragEvent) => ({ x: e.clientX - innerWidth / 2, y: e.clientY - innerHeight / 2 })
  const over = (e: ReactDragEvent) => {
    e.preventDefault()
    e.dataTransfer.dropEffect = 'copy'
    const { x, y } = fromMiddle(e)
    leanX.set(x * 0.07)
    leanY.set(y * 0.07)
    setNear(Math.hypot(x, y) < BUBBLE)
  }
  const leave = () => { setDragging(null); setNear(false) }
  const drop = (e: ReactDragEvent) => {
    e.preventDefault()
    leave()
    const names = [...e.dataTransfer.files].map((f) => f.name)
    if (!names.length) return
    addFiles(e.dataTransfer.files)
    leanX.set(0)
    leanY.set(0)
    setDropped({ ...fromMiddle(e), names })
    setTimeout(() => setDropped(null), 1150)
  }

  const veil = dragging !== null || dropped !== null
  const files = dropped?.names.length ?? dragging ?? 0
  const chips = dropped ? [...dropped.names.slice(0, 4), ...(dropped.names.length > 4 ? [t.upload.more(dropped.names.length - 4)] : [])] : []

  return (
    <>
      <AnimatePresence>
        {veil && (
          <motion.div
            key="veil"
            aria-hidden
            className="fixed inset-0 z-50 bg-[radial-gradient(circle_at_50%_50%,rgb(255_255_255/0.8),rgb(215_236_255/0.62)_55%,rgb(215_236_255/0.5))] backdrop-blur-md"
            initial={{ opacity: 0 }}
            animate={{ opacity: 1 }}
            exit={{ opacity: 0, transition: { duration: 0.4 } }}
            onDragOver={over}
            onDragLeave={leave}
            onDrop={drop}
          >
            {/* Nothing inside takes the pointer, so leaving the screen is the only dragleave. */}
            <div className="pointer-events-none absolute inset-0 grid place-items-center">
              <motion.div style={{ x: leanX, y: leanY }} className="relative">
                {!dropped && [0, 0.8, 1.6].map((delay) => (
                  <span
                    key={delay}
                    className="absolute inset-0 animate-[ripple_2.4s_cubic-bezier(0.2,0.6,0.3,1)_infinite] rounded-full border-2 border-white opacity-0 shadow-[0_0_28px_rgb(96_165_250/0.45)]"
                    style={{ animationDelay: `${delay}s` }}
                  />
                ))}
                {dropped && (
                  <motion.span
                    className="absolute inset-0 rounded-full border-2 border-white"
                    initial={{ scale: 1, opacity: 0 }}
                    animate={{ scale: [1, 2.4], opacity: [0.9, 0] }}
                    transition={{ delay: 0.55, duration: 0.8, ease: 'easeOut' }}
                  />
                )}
                <motion.div layoutId="upload-bubble" layoutCrossfade={false} className="rounded-full">
                  <motion.div
                    animate={dropped ? { scale: [1, 1.2, 0.92, 1.04, 1] } : { scale: near ? 1.12 : 1 }}
                    transition={dropped ? { delay: 0.45, duration: 0.7 } : { type: 'spring', bounce: 0.45, visualDuration: 0.35 }}
                  >
                    <Bubble size={BUBBLE} />
                  </motion.div>
                </motion.div>
              </motion.div>
            </div>
            <p className="pointer-events-none absolute inset-x-4 top-[calc(50%+128px)] text-center text-2xl font-light tracking-tight">
              {dropped ? t.upload.adding(files) : t.upload.drop(files)}
            </p>
            <div className="pointer-events-none absolute left-1/2 top-1/2">
              {chips.map((name, i) => {
                const Icon = iconFor(name)
                const delay = i * 0.07
                const leg = { duration: 0.6, delay }
                return (
                  <motion.span
                    key={i}
                    className="glass absolute flex -translate-x-1/2 -translate-y-1/2 items-center gap-2 whitespace-nowrap !rounded-full py-1.5 pl-2.5 pr-3.5 text-sm font-medium"
                    initial={{ x: dropped!.x + i * 14, y: dropped!.y + i * 10, rotate: (i - 1.5) * 5, scale: 1, opacity: 0 }}
                    animate={{ x: 0, y: 0, rotate: 0, scale: 0.2, opacity: [0, 1, 1, 0] }}
                    transition={{
                      // x eases in and y eases out, which bends the straight path into an arc
                      x: { ...leg, ease: [0.55, 0, 0.85, 0.35] },
                      y: { ...leg, ease: [0.15, 0.65, 0.35, 1] },
                      rotate: leg,
                      scale: { ...leg, ease: [0.7, 0, 0.9, 0.5] },
                      opacity: { ...leg, times: [0, 0.1, 0.75, 1] },
                    }}
                  >
                    <Icon className="size-4 text-sky" strokeWidth={2} />
                    <span className="max-w-[14rem] truncate">{name}</span>
                  </motion.span>
                )
              })}
            </div>
          </motion.div>
        )}
      </AnimatePresence>
      <AnimatePresence>{upload && !veil && <Tray key="tray" upload={upload} />}</AnimatePresence>
    </>
  )
}

/** The bubble in the corner: it fills with the share sent, then turns deep sky with a tick, or red with a cross. */
function Tray({ upload }: { upload: Upload }) {
  const { t } = useI18n()
  const { files, sent, state, result } = upload
  const level = state === 'sending' ? 14 + sent * 72 : 100
  return (
    <motion.div
      role="status"
      className="glass fixed bottom-24 right-4 z-40 flex max-w-[min(24rem,calc(100vw-2rem))] items-center gap-3 !rounded-full py-2 pl-2 pr-5 sm:bottom-6 sm:right-6"
      initial={{ opacity: 0, y: 18 }}
      animate={state === 'failed' ? { opacity: 1, y: 0, x: [0, -7, 7, -4, 4, 0] } : { opacity: 1, y: 0 }}
      exit={{ opacity: 0, y: 18, transition: { duration: 0.3 } }}
    >
      {/* The drop screen's bubble flies here and becomes this one. Without the crossfade it stays solid in flight. */}
      <motion.span
        layoutId="upload-bubble"
        layoutCrossfade={false}
        transition={{ layout: { type: 'spring', bounce: 0.25, visualDuration: 0.6 } }}
        className="relative size-12 shrink-0 overflow-hidden rounded-full border border-white bg-[#dcebfd] shadow-[inset_0_2px_6px_rgb(0_40_100/0.15),0_8px_18px_-8px_rgb(96_165_250/0.9)] transition-colors duration-500"
        style={{ color: state === 'failed' ? '#f43f5e' : state === 'done' ? '#2563eb' : '#60a5fa' }}
      >
        <motion.span
          className="absolute inset-x-0 bottom-0 bg-current"
          initial={{ height: '0%' }}
          animate={{ height: `${level}%` }}
          transition={{ type: 'spring', bounce: 0.2, visualDuration: 0.6 }}
        >
          <svg viewBox="0 0 120 8" preserveAspectRatio="none" className="absolute bottom-full left-0 h-1.5 w-[200%] animate-[wave_1.4s_linear_infinite] fill-current">
            <path d="M0 4 Q15 0 30 4 T60 4 T90 4 T120 4 V8 H0 Z" />
          </svg>
        </motion.span>
        {state === 'done' && [20, 44, 66, 32].map((left, i) => (
          <motion.span
            key={i}
            className="absolute bottom-0 size-1.5 rounded-full bg-white/85"
            style={{ left: `${left}%` }}
            initial={{ y: 0, opacity: 0 }}
            animate={{ y: -46, opacity: [0, 1, 0] }}
            transition={{ duration: 1.1, delay: 0.3 + i * 0.12, ease: 'easeOut' }}
          />
        ))}
        <span className="absolute inset-[6%_18%_55%_18%] rounded-full bg-gradient-to-b from-white/80 to-white/0" />
        {/* The mark grows in from half its size as it fades in: nothing appears out of nothing. */}
        {state !== 'sending' && (
          <motion.span
            className="absolute inset-0 grid place-items-center text-white drop-shadow-[0_1px_3px_rgb(0_40_30/0.4)]"
            initial={{ scale: 0.5, opacity: 0, rotate: -30 }}
            animate={{ scale: 1, opacity: 1, rotate: 0 }}
            transition={{ type: 'spring', bounce: 0.3, visualDuration: 0.4, delay: 0.25 }}
          >
            {state === 'done' ? <Check className="size-6" strokeWidth={3} /> : <X className="size-6" strokeWidth={3} />}
          </motion.span>
        )}
      </motion.span>
      <span className="grid min-w-0 leading-tight">
        <span className="truncate font-medium">
          {state === 'done' ? result!.title : state === 'failed' ? t.upload.notAdded : t.upload.adding(files.length)}
        </span>
        <span className="truncate text-[13px] text-soft">
          {state === 'done'
            ? (result!.description ?? files.map((f) => f.name).join(', '))
            : state === 'failed'
              ? files.map((f) => f.name).join(', ')
              : sent === 0
                ? t.upload.sending
                : sent < 1
                  ? <span aria-hidden><AnimatedCounter value={Math.round(sent * 100)} />{t.upload.sent}</span>
                  : t.upload.almost}
        </span>
      </span>
    </motion.div>
  )
}
