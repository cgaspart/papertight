import { toast } from '@/components/ui/toast'
import { useI18n } from '@/lib/i18n'
import { useSession } from '@/store'

/** The person's own address for mailing documents in; nothing when mail-in is off. */
export function MailIn() {
  const address = useSession().session?.mail_in
  const { t } = useI18n()
  if (!address) return null
  const copy = () =>
    navigator.clipboard.writeText(address).then(() => toast.success(t.common.addressCopied), () => toast.error(t.common.couldNotCopy))
  return (
    <p className="-mt-3 flex flex-wrap items-center gap-x-2 gap-y-1 text-sm text-soft">
      <span>{t.upload.orEmail}</span>
      <span className="break-all font-mono text-ink">{address}</span>
      <button type="button" className="btn-quiet !px-3 !py-1 text-[13px]" onClick={copy}>{t.common.copy}</button>
    </p>
  )
}
