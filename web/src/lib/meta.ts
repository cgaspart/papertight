// Keeps the browser tab title and basic meta tags in sync during client-side navigation.
import { useEffect } from 'react'

type PageMeta = {
  title: string
  description?: string
  canonicalPath?: string
  noindex?: boolean
}

function upsertMeta(attr: 'name' | 'property', key: string, content: string) {
  let tag = document.head.querySelector<HTMLMetaElement>(`meta[${attr}="${key}"]`)
  if (!tag) {
    tag = document.createElement('meta')
    tag.setAttribute(attr, key)
    document.head.appendChild(tag)
  }
  tag.content = content
}

export function usePageMeta({ title, description, noindex }: PageMeta) {
  useEffect(() => {
    document.title = title
    if (description) upsertMeta('name', 'description', description)
    if (noindex !== undefined) upsertMeta('name', 'robots', noindex ? 'noindex, nofollow' : 'index, follow')
  }, [title, description, noindex])
}
