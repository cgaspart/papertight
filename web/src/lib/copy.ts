// Both languages together for unit tests. Browser code uses i18n.tsx to load one at a time.
import { en, SUPPORT, type Copy } from './copy-en.ts'
import { fr } from './copy-fr.ts'
import type { Lang } from './lang.ts'

export { SUPPORT, type Copy }
export const copy: Record<Lang, Copy> = { en, fr }
