export type ErrorKind =
  | 'unauthenticated'
  | 'forbidden'
  | 'not-found'
  | 'conflict'
  | 'invalid'
  | 'server'
  | 'network'
  | 'timeout'

export class APIError extends Error {
  constructor(
    public status: number,
    public body: string,
    message: string,
    public kind: ErrorKind = kindForStatus(status),
    // False only when the request is known never to have left the browser.
    public dispatched: boolean = true,
  ) {
    super(message)
    this.name = 'APIError'
  }
}

export function kindForStatus(status: number): ErrorKind {
  switch (status) {
    case 401:
      return 'unauthenticated'
    case 403:
      return 'forbidden'
    case 404:
      return 'not-found'
    case 409:
      return 'conflict'
    case 400:
    case 413:
    case 415:
    case 422:
      return 'invalid'
    default:
      return 'server'
  }
}

// Set above the backend's default request timeout for the AWX wake
// (`max_startup_wait`, 1260 seconds), which a switch-source call can wait
// on. A call that runs longer ends in `timeout`, whose text says the
// action may have run.
export const DEFAULT_TIMEOUT_MS = 1_500_000

export type ApiCallOptions = RequestInit & { timeoutMs?: number }

export async function apiCall<T>(
  path: string,
  options?: ApiCallOptions,
): Promise<T> {
  const { timeoutMs = DEFAULT_TIMEOUT_MS, ...init } = options ?? {}
  if (init.signal?.aborted) {
    throw new APIError(0, '', 'Request cancelled', 'network', false)
  }
  const timeout = AbortSignal.timeout(timeoutMs)
  const signal = init.signal ? AbortSignal.any([init.signal, timeout]) : timeout

  let response: Response
  let text: string
  try {
    response = await fetch(path, {
      ...init,
      signal,
      headers: {
        'Content-Type': 'application/json',
        ...init.headers,
      },
    })
    text = await response.text()
  } catch (e) {
    if (e instanceof Error && e.name === 'TimeoutError') {
      throw new APIError(0, '', 'Request timed out', 'timeout')
    }
    throw new APIError(0, '', e instanceof Error ? e.message : 'Network error', 'network')
  }

  let data: unknown
  let isJson = true
  try {
    data = JSON.parse(text)
  } catch {
    isJson = false
  }

  if (!response.ok) {
    const error = (data as { error?: unknown } | null)?.error
    // An error the console passed through from AWX or NetBox is not about the
    // console session, whatever its status.
    const passedThrough = typeof data === 'object' && data !== null && 'upstream' in data
    throw new APIError(
      response.status,
      text,
      typeof error === 'string' && error ? error : `API error: ${response.status}`,
      passedThrough ? 'server' : undefined,
    )
  }
  if (!isJson) {
    throw new APIError(response.status, text, 'The reply was not JSON', 'server')
  }
  return data as T
}
