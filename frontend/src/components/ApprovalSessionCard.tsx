import { useEffect, useState } from 'react'
import { useQueryClient } from '@tanstack/react-query'
import { QRCodeSVG } from 'qrcode.react'
import { APIError } from '../api/client'
import { useCurrentUser, usePlatformTrust, useStartApprovalSession } from '../api/hooks'
import type { ApprovalEntry, ApprovalSession } from '../api/types'
import { approvalSessionLink, type ApprovalScreenName } from '../lib/approvalLink'

const EXPIRED = 'This session has expired. Start a new one.'
const FAILED =
  "The approval service didn't answer. If a session started, it ends by itself within 10 minutes. Try again."

const ACTIONS: { entry: ApprovalEntry; label: string }[] = [
  { entry: 'enroll', label: 'Add a device' },
  { entry: 'remove', label: 'Remove a device' },
]
const SCREEN: Record<ApprovalEntry, ApprovalScreenName> = {
  enroll: 'new', remove: 'remove', unseal: 'unseal',
}
const LINK_CLASS = 'text-accent-blue hover:text-accent-blue/80 text-sm'

function useNow(active: boolean): number {
  const [now, setNow] = useState(() => Date.now())
  useEffect(() => {
    if (!active) return
    const timer = setInterval(() => setNow(Date.now()), 1000)
    return () => clearInterval(timer)
  }, [active])
  return now
}

// The unlock happens on the approval page, so nothing here learns that the store opened.
// While an unseal session is live, ask for fresh health every 5 s: short enough that the
// warning clears soon after the unlock, and one small read each time. The query's own 30 s
// refetch skips a hidden tab, and "Continue on this device" opens another tab. A tab that
// shows again therefore refetches at once. A reply still on its way is kept, so a slow
// answer lands instead of being replaced at every turn.
const UNSEAL_POLL_MS = 5000

function useRefreshHealthWhile(active: boolean) {
  const queryClient = useQueryClient()
  useEffect(() => {
    if (!active) return
    const refresh = () => {
      void queryClient.invalidateQueries({ queryKey: ['workspace', 'health'] }, { cancelRefetch: false })
    }
    const onVisible = () => { if (document.visibilityState === 'visible') refresh() }
    const timer = setInterval(refresh, UNSEAL_POLL_MS)
    document.addEventListener('visibilitychange', onVisible)
    return () => {
      clearInterval(timer)
      document.removeEventListener('visibilitychange', onVisible)
    }
  }, [active, queryClient])
}

/**
 * Starts a later enrollment or a removal on the approval service and shows the session
 * link as a QR code, the short code, the page's address and the expiry. It renders nothing
 * while the value is off. A session lives in this component's state only: a reload clears
 * it, and it never reaches a query, storage or a log.
 */
export default function ApprovalSessionCard({ only }: { only?: { entry: ApprovalEntry; label: string } }) {
  // A failed read hides the card: the console shows nothing it could not confirm.
  const { data: user, isError: userFailed } = useCurrentUser()
  const enabled = !userFailed && user?.approval_enabled === true && user.role === 'admin'
  const { data: trust, isError: trustFailed } = usePlatformTrust(enabled)
  const start = useStartApprovalSession()
  const [session, setSession] = useState<ApprovalSession | null>(null)
  const [entry, setEntry] = useState<ApprovalEntry | null>(null)
  const [message, setMessage] = useState('')
  const [secondCode, setSecondCode] = useState(false)
  const now = useNow(session !== null)
  const expired = session !== null && now >= session.expires_at * 1000
  useRefreshHealthWhile(entry === 'unseal' && session !== null && !expired)
  const pageName = trustFailed ? '' : (trust?.approval_page_name ?? '')
  if (!enabled || !pageName) return null

  const begin = async (next: ApprovalEntry) => {
    setMessage('')
    setSession(null)
    setEntry(null)
    setSecondCode(false)
    try {
      setSession(await start.mutateAsync(next))
      setEntry(next)
    } catch (err: unknown) {
      setMessage(err instanceof APIError && err.status !== 404 && err.kind !== 'network' && err.kind !== 'timeout'
          ? err.message
          : FAILED)
    }
  }

  const adding = entry === 'enroll'
  const firstLink = session
    ? approvalSessionLink(pageName, session.session, entry ? SCREEN[entry] : 'remove')
    : ''
  const continueLink = session
    ? approvalSessionLink(pageName, session.session, adding ? 'approve' : SCREEN[entry ?? 'remove'])
    : ''

  return (
    <div data-testid="approval-session-card" className={only ? 'mt-2' : 'bg-panel border border-border rounded-lg mb-6'}>
      {!only && (
        <div className="p-4 border-b border-border">
          <h2 className="font-bold text-sm text-text">Approval sessions</h2>
        </div>
      )}
      <div className={only ? '' : 'p-4'}>
        {!only && (
          <p className="text-sm text-muted mb-4">
            Add a device to this installation, or remove one. A session lasts 10 minutes.
          </p>
        )}
        <div className="flex flex-wrap gap-2">
          {(only ? [only] : ACTIONS).map(({ entry: name, label }) => (
            <button
              key={name}
              type="button"
              onClick={() => begin(name)}
              disabled={start.isPending}
              className="px-3 py-2 rounded-lg font-medium transition-colors bg-accent-blue text-bg hover:bg-accent-blue/90 text-sm disabled:opacity-60"
            >
              {label}
            </button>
          ))}
        </div>
        {start.isPending && <p role="status" className="mt-4 text-sm text-muted">Starting the session.</p>}
        {message && <p role="alert" className="mt-4 text-sm text-red-300">{message}</p>}
        {session && expired && <p role="status" className="mt-4 text-sm text-muted">{EXPIRED}</p>}
        {session && !expired && (
          <div className="mt-4">
            <p className="text-sm text-text mb-2">
              {adding
                ? 'Scan this code with the new device.'
                : 'Scan this code with a device that already has a passkey, or continue here.'}
            </p>
            <div className="flex justify-center p-4 bg-bg rounded-xl border border-border">
              <QRCodeSVG value={firstLink} size={180} level="M" />
            </div>
            <div className="mt-3 flex flex-wrap items-center gap-4">
              <a href={continueLink} target="_blank" rel="noopener noreferrer" className={LINK_CLASS}>
                Continue on this device
              </a>
              {adding && (
                <button
                  type="button"
                  onClick={() => setSecondCode(true)}
                  disabled={secondCode}
                  className="px-3 py-2 rounded-lg font-medium transition-colors bg-accent-blue text-bg hover:bg-accent-blue/90 text-sm disabled:opacity-60"
                >
                  Use another device to approve
                </button>
              )}
            </div>
            {secondCode && (
              <div className="mt-4">
                <p className="text-sm text-text mb-2">
                  Scan this code with a device that has a passkey for {pageName}.
                </p>
                <div className="flex justify-center p-4 bg-bg rounded-xl border border-border">
                  <QRCodeSVG value={approvalSessionLink(pageName, session.session, 'approve')} size={180} level="M" />
                </div>
              </div>
            )}
            <dl className="mt-3 space-y-2 text-sm text-text">
              <div className="flex gap-4">
                <dt className="text-[11px] text-muted uppercase tracking-wider font-semibold w-24 shrink-0 pt-0.5">Short code</dt>
                <dd><code data-testid="approval-code" className="font-mono text-lg tracking-widest">{session.code}</code></dd>
              </div>
              <div className="flex gap-4">
                <dt className="text-[11px] text-muted uppercase tracking-wider font-semibold w-24 shrink-0 pt-0.5">Address</dt>
                <dd className="break-all">{pageName}</dd>
              </div>
              <div className="flex gap-4">
                <dt className="text-[11px] text-muted uppercase tracking-wider font-semibold w-24 shrink-0 pt-0.5">Expires</dt>
                <dd>{new Date(session.expires_at * 1000).toLocaleTimeString()}</dd>
              </div>
            </dl>
          </div>
        )}
      </div>
    </div>
  )
}
