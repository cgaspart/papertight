import './fonts.css'
import './index.css'

import { Component, StrictMode, type ErrorInfo, type ReactNode } from 'react'
import { MotionConfig } from 'motion/react'
import { flushSync } from 'react-dom'
import { createRoot } from 'react-dom/client'
import { BrowserRouter } from 'react-router'

import App, { preloadRoute } from './App'
import { LangProvider, loadCopy, useI18n } from './lib/i18n'
import { detectLang } from './lib/lang'
import { withSupport } from './lib/support'

class ErrorBoundary extends Component<{ children: ReactNode }, { crashed: boolean }> {
  state = { crashed: false }
  static getDerivedStateFromError() {
    return { crashed: true }
  }
  /** The app has drawn the page, or its crash screen: the bubble that waited for it goes, and the page is shown
   *  (`boot` in index.html and index.css). Hides `#boot` after its composited fade so CSS never transitions `visibility`. */
  componentDidMount() {
    const page = document.documentElement
    if (page.classList.contains('boot')) {
      page.classList.replace('boot', 'booted')
      const boot = document.getElementById('boot')
      if (boot) {
        const hide = () => page.classList.add('boot-done')
        boot.addEventListener('transitionend', hide, { once: true })
        setTimeout(hide, 450)
      }
    }
  }
  componentDidCatch(error: Error, info: ErrorInfo) {
    window.dispatchEvent(new CustomEvent('classeur:render-error', {
      detail: { error, componentStack: info.componentStack },
    }))
  }
  render() {
    if (!this.state.crashed) return this.props.children
    return <Crash />
  }
}

function Crash() {
  const { t } = useI18n()
  return (
    <div className="grid min-h-dvh place-items-center p-4">
      <div role="alert" className="glass grid max-w-[26rem] justify-items-center gap-4 p-7 text-center">
        <h1 className="text-2xl font-light tracking-tight">{t.crash.title}</h1>
        <p className="text-sm text-soft">{t.crash.body}</p>
        <p className="text-sm text-soft">{withSupport(t.crash.contact)}</p>
        <button type="button" className="btn-lime" onClick={() => window.location.reload()}><span className="relative">{t.crash.reload}</span></button>
      </div>
    </div>
  )
}

const initialLang = detectLang()
const [initialCopy] = await Promise.all([loadCopy(initialLang), preloadRoute(location.pathname)])

const root = createRoot(document.getElementById('root')!)
flushSync(() => {
  root.render(
    <StrictMode>
      <LangProvider lang={initialLang} initialCopy={initialCopy}>
      <ErrorBoundary>
        <BrowserRouter>
          {/* Someone who asked their system for less motion gets fades in place of movement. */}
          <MotionConfig reducedMotion="user">
            <App />
          </MotionConfig>
        </BrowserRouter>
      </ErrorBoundary>
      </LangProvider>
    </StrictMode>,
  )
})
