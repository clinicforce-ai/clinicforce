export class ApiError extends Error {
  readonly status: number
  readonly requestId?: string
  readonly code?: string

  constructor(status: number, message: string, requestId?: string, code?: string) {
    super(requestId ? `${message} Support reference: ${requestId}` : message)
    this.name = 'ApiError'
    this.status = status
    this.requestId = requestId
    this.code = code
  }
}

export const REQUEST_TIMEOUT_MS = 45_000

export interface RequestContext {
  staffIntakeId?: string
  timeoutMs?: number
  readBody?: (response: Response) => Promise<unknown>
}

export function detailFrom(body: unknown, fallback: string): string {
  if (!body || typeof body !== 'object' || !('detail' in body)) return fallback
  if (typeof body.detail === 'string') return body.detail
  if (Array.isArray(body.detail)) {
    const messages = body.detail
      .map((item) =>
        item && typeof item === 'object' && 'msg' in item && typeof item.msg === 'string'
          ? item.msg.replace(/^Value error, /, '')
          : null,
      )
      .filter((message): message is string => Boolean(message))
    if (messages.length) return messages.join(' ')
  }
  return fallback
}

export async function request<T>(
  path: string,
  init: RequestInit = {},
  context: RequestContext = {},
): Promise<T> {
  const controller = new AbortController()
  const timeout = window.setTimeout(
    () => controller.abort(),
    context.timeoutMs ?? REQUEST_TIMEOUT_MS,
  )
  try {
    const headers = new Headers(init.headers)
    if (context.staffIntakeId && path.startsWith('/api/doctor/insurance'))
      headers.set('X-ClinicForce-Intake', context.staffIntakeId)
    const response = await fetch(path, {
      ...init,
      headers,
      credentials: 'same-origin',
      signal: controller.signal,
    })
    const body: unknown =
      response.ok && context.readBody
        ? await context.readBody(response)
        : await response.json().catch(() => null)
    if (!response.ok) {
      throw new ApiError(
        response.status,
        detailFrom(body, `Request failed (${response.status}).`),
        response.headers.get('X-ClinicForce-Request-ID') || undefined,
        body && typeof body === 'object' && 'code' in body && typeof body.code === 'string'
          ? body.code
          : undefined,
      )
    }
    return body as T
  } catch (error) {
    if (error instanceof ApiError) throw error
    if (error instanceof DOMException && error.name === 'AbortError') {
      throw new ApiError(408, 'The request took too long. Check your connection and try again.')
    }
    throw new ApiError(0, 'Unable to reach ClinicForce. Check your connection and try again.')
  } finally {
    window.clearTimeout(timeout)
  }
}

export function json(body: object): RequestInit {
  return {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  }
}
