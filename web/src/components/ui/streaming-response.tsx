// Streaming Markdown renderer for cited chat responses.
import { Check, Copy } from 'lucide-react'
import { Fragment, useMemo, useState, type ComponentProps, type ReactNode } from 'react'

import { useI18n } from '@/lib/i18n'
import { parseBlocks, parseInline, type Align, type Block, type Inline } from '@/lib/markdown'
import { cn } from '@/lib/utils'

export type StreamingResponseStatus = 'streaming' | 'done' | 'stopped'
export type StreamingResponseFeedback = 'up' | 'down' | null

export type StreamingResponseProps = Omit<ComponentProps<'div'>, 'children'> & {
  text: string
  status?: StreamingResponseStatus
  actions?: boolean
  defaultFeedback?: StreamingResponseFeedback
  onFeedback?: (feedback: StreamingResponseFeedback) => void
}

function alignClass(align: Align): string {
  if (align === 'right') return 'text-right tabular-nums'
  if (align === 'center') return 'text-center'
  return 'text-left'
}

function renderInline(nodes: Inline[], keyPrefix: string): ReactNode[] {
  return nodes.map((node, index) => {
    const key = `${keyPrefix}-${index}`
    switch (node.type) {
      case 'text':
        return <Fragment key={key}>{node.text}</Fragment>
      case 'strong':
        return <strong key={key} className="font-semibold text-ink">{renderInline(node.children, key)}</strong>
      case 'em':
        return <em key={key}>{renderInline(node.children, key)}</em>
      case 'del':
        return <del key={key} className="text-soft">{renderInline(node.children, key)}</del>
      case 'code':
        return (
          <code key={key} className="rounded bg-ink/8 px-1.5 py-0.5 font-mono text-[0.88em]">
            {node.text}
          </code>
        )
      case 'link': {
        const inner = renderInline(node.children, key)
        if (!node.href) return <span key={key}>{inner}</span>
        const external = /^https?:|^mailto:/i.test(node.href)
        return (
          <a
            key={key}
            href={node.href}
            {...(external ? { target: '_blank', rel: 'noreferrer noopener' } : {})}
          >
            {inner}
          </a>
        )
      }
    }
  })
}

function CodeBlock({ lang, text }: { lang: string; text: string }) {
  const { t } = useI18n()
  const [copied, setCopied] = useState(false)

  const copyCode = () => {
    navigator.clipboard?.writeText(text).then(() => {
      setCopied(true)
      window.setTimeout(() => setCopied(false), 1600)
    }, () => {})
  }

  return (
    <div className="my-3 overflow-hidden rounded-xl border border-edge bg-white/80">
      <div className="flex items-center justify-between border-b border-edge/80 bg-black/[0.02] px-3 py-1.5 text-xs text-soft">
        <span className="font-mono">{lang || 'text'}</span>
        <button
          type="button"
          onClick={copyCode}
          className="inline-flex cursor-pointer items-center gap-1 rounded-md px-1.5 py-0.5 text-soft transition-colors hover:bg-black/5 hover:text-ink"
        >
          {copied
            ? <><Check aria-hidden className="size-3.5 text-leaf" />{t.code.copied}</>
            : <><Copy aria-hidden className="size-3.5" />{t.code.copy}</>}
        </button>
      </div>
      <pre className="overflow-x-auto p-3 font-mono text-[13px] leading-relaxed text-ink">
        <code>{text}</code>
      </pre>
    </div>
  )
}

function renderBlock(block: Block, index: number, final: boolean): ReactNode {
  const key = `b-${index}`
  switch (block.type) {
    case 'p':
      return (
        <p key={key} className="whitespace-pre-wrap break-words">
          {renderInline(parseInline(block.text, final), key)}
        </p>
      )
    case 'h': {
      const content = renderInline(parseInline(block.text, final), key)
      if (block.level <= 2) return <h2 key={key} className="mt-4 text-lg font-semibold text-ink first:mt-0">{content}</h2>
      if (block.level === 3) return <h3 key={key} className="mt-3 text-[15.5px] font-semibold text-ink first:mt-0">{content}</h3>
      return <h4 key={key} className="mt-2.5 text-sm font-semibold text-ink first:mt-0">{content}</h4>
    }
    case 'quote':
      return (
        <blockquote key={key} className="border-l-2 border-sky/60 pl-3 text-soft">
          {renderInline(parseInline(block.text, final), key)}
        </blockquote>
      )
    case 'ul':
      return (
        <ul key={key} className="grid list-disc gap-1 pl-5">
          {block.items.map((item, i) => (
            <li key={`${key}-li-${i}`} style={block.depths[i] ? { marginLeft: `${block.depths[i] * 1.1}rem` } : undefined}>
              {renderInline(parseInline(item, final), `${key}-li-${i}`)}
            </li>
          ))}
        </ul>
      )
    case 'ol':
      return (
        <ol key={key} start={block.start} className="grid list-decimal gap-1 pl-5">
          {block.items.map((item, i) => (
            <li key={`${key}-li-${i}`} style={block.depths[i] ? { marginLeft: `${block.depths[i] * 1.1}rem` } : undefined}>
              {renderInline(parseInline(item, final), `${key}-li-${i}`)}
            </li>
          ))}
        </ol>
      )
    case 'code':
      return <CodeBlock key={key} lang={block.lang} text={block.text} />
    case 'hr':
      return <hr key={key} className="my-3 border-edge" />
    case 'table':
      return (
        <div key={key} className="my-2 overflow-x-auto rounded-xl border border-edge bg-white/70">
          <table className="w-full border-collapse text-sm">
            <thead>
              <tr className="border-b border-edge bg-black/[0.025]">
                {block.head.map((cell, c) => (
                  <th key={`${key}-h-${c}`} className={cn('px-3 py-2 font-semibold text-ink', alignClass(block.align[c]))}>
                    {renderInline(parseInline(cell, final), `${key}-h-${c}`)}
                  </th>
                ))}
              </tr>
            </thead>
            <tbody>
              {block.rows.map((row, r) => (
                <tr key={`${key}-r-${r}`} className="border-t border-edge/70">
                  {row.map((cell, c) => (
                    <td key={`${key}-r-${r}-c-${c}`} className={cn('px-3 py-2 align-top text-ink', alignClass(block.align[c]))}>
                      {renderInline(parseInline(cell, final), `${key}-r-${r}-c-${c}`)}
                    </td>
                  ))}
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )
  }
}

export function StreamingResponse({
  text,
  status = 'done',
  className,
  ...props
}: StreamingResponseProps) {
  const final = status !== 'streaming'
  const blocks = useMemo(() => (text ? parseBlocks(text, final) : []), [text, final])

  if (!text && !final) return null

  return (
    <div
      data-slot="streaming-response"
      className={cn('grid min-w-0 gap-2.5 text-ink', className)}
      {...props}
    >
      {blocks.map((block, index) => renderBlock(block, index, final))}
      {!final && (
        <span
          aria-hidden
          className="inline-block h-4 w-1.5 rounded-full bg-sky/75 motion-safe:animate-pulse"
        />
      )}
    </div>
  )
}

export default StreamingResponse
