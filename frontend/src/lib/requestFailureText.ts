import { APIError, type ErrorKind } from '../api/client'

// The console says nothing changed only for its own refusal: a 4xx answer
// whose body has no `upstream` field. A 5xx, or an error the console passed
// through from AWX or NetBox (the body names its `upstream`), can follow a
// side effect, as can a lost connection, a timeout or a reply that is not
// JSON. Those leave the outcome unknown.
export function isConsoleRefusal(error: unknown): boolean {
  if (!(error instanceof APIError) || error.status < 400 || error.status >= 500) return false
  try {
    const body: unknown = JSON.parse(error.body)
    return typeof body === 'object' && body !== null && !('upstream' in body)
  } catch {
    return false
  }
}

export const REQUEST_FORBIDDEN_TEXT = "You don't have access to do that, so nothing was changed."
export const REQUEST_INVALID_TEXT =
  'The console refused the request as sent, so nothing was changed. Check the values, then retry.'
export const REQUEST_NOT_FOUND_TEXT =
  'The console could not find that item, so nothing was changed. Refresh to see the current state.'
export const REQUEST_CONFLICT_TEXT =
  'The current state does not allow that, so nothing was changed. Refresh, then retry.'
export const REQUEST_UNKNOWN_TEXT =
  'The console could not confirm the result, so the action may have run. ' +
  'Check the current state before you retry.'
export const REQUEST_NETWORK_TEXT =
  'The connection failed before the console answered, so the action may have run. ' +
  'Check the current state before you retry.'
export const REQUEST_TIMEOUT_TEXT =
  'The console did not answer in time, so the action may have run. ' +
  'Check the current state before you retry.'
export const REQUEST_UNAUTHENTICATED_TEXT =
  'Your session has ended. Sign in again, then check whether the action ran.'

const REFUSAL_TEXT: Partial<Record<ErrorKind, string>> = {
  forbidden: REQUEST_FORBIDDEN_TEXT,
  invalid: REQUEST_INVALID_TEXT,
  'not-found': REQUEST_NOT_FOUND_TEXT,
  conflict: REQUEST_CONFLICT_TEXT,
}

export function requestFailureText(error: unknown): string {
  if (!(error instanceof APIError)) return REQUEST_UNKNOWN_TEXT
  if (error.kind === 'unauthenticated') return REQUEST_UNAUTHENTICATED_TEXT
  if (error.kind === 'network') return REQUEST_NETWORK_TEXT
  if (error.kind === 'timeout') return REQUEST_TIMEOUT_TEXT
  if (isConsoleRefusal(error)) return REFUSAL_TEXT[error.kind] ?? REQUEST_UNKNOWN_TEXT
  return REQUEST_UNKNOWN_TEXT
}
