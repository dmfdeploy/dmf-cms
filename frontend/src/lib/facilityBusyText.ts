import { APIError } from '../api/client'
import type { FacilityBusyBody, Operation } from '../api/types'
import { requestFailureText } from './requestFailureText'

export const BLOCKING_HEADING = 'Blocking operation'
export const BLOCKING_LABELS = { action: 'Action', target: 'Target', state: 'State', id: 'Operation ID' }

export const ACKNOWLEDGE_BUTTON = 'Acknowledge operation'
export const ACKNOWLEDGE_DESCRIPTION =
  "Lifts this operation's block when it succeeds, and tries to write your reason to the activity log. " +
  'The console does not check that the facility is clean, so tear down before you deploy again.'
export const ACKNOWLEDGE_CONFIRM = 'Acknowledge'
export const ACKNOWLEDGE_PENDING =
  'Checking whether this operation can be acknowledged. If the automation service has to start first, ' +
  'this can take many minutes.'
export const ACKNOWLEDGE_DONE = 'This operation no longer blocks the facility.'
export const ACKNOWLEDGED_OPERATION =
  'An administrator acknowledged this operation. The console did not check whether the facility was clean.'

const REFUSAL_TEXT: Record<string, string> = {
  'job-running':
    'The automation job for this operation has not finished, so the operation was not acknowledged. ' +
    'Retry after it finishes.',
  'job-unreadable':
    'The automation job could not be checked, so the operation was not acknowledged. ' +
    'Check the automation service, then retry.',
  'state-changed':
    'The operation changed during the check, so the console did not acknowledge it. Refresh, then retry.',
  'not-dirty':
    'This operation is not in a state you can acknowledge, so nothing was changed. ' +
    'Refresh to see the current state.',
}

function errorBody(error: unknown): Record<string, unknown> | null {
  if (!(error instanceof APIError)) return null
  try {
    const body: unknown = JSON.parse(error.body)
    return typeof body === 'object' && body !== null ? (body as Record<string, unknown>) : null
  } catch {
    return null
  }
}

/** The body of a `facility-busy` refusal, or null for any other error. */
export function parseFacilityBusy(error: unknown): FacilityBusyBody | null {
  const body = errorBody(error)
  if (error instanceof APIError && error.status === 409 && body?.error === 'facility-busy' && typeof body.message === 'string') {
    return body as unknown as FacilityBusyBody
  }
  return null
}

/** The text for a refused acknowledge; other failures use the shared request text. */
export function acknowledgeFailureText(error: unknown): string {
  const token = error instanceof APIError && error.status === 409 ? errorBody(error)?.error : null
  return (typeof token === 'string' && REFUSAL_TEXT[token]) || requestFailureText(error)
}

/** A failed operation that an administrator acknowledged. */
export function isAcknowledged(operation: Operation): boolean {
  return operation.state === 'run_failed' && (operation.error ?? '').includes('detail=operator-acknowledged')
}
