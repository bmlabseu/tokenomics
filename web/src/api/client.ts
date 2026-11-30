/* The HTTP boundary.
 *
 * Session cookie auth, same-origin, with Django's CSRF token echoed in
 * `X-CSRFToken` (settings set `CSRF_COOKIE_HTTPONLY = False` precisely so this
 * can read it). Nothing here takes a tenant from a query parameter -- the slug
 * is a path segment, which is the only place the backend will honour it. */

import type { ApiErrorBody } from './types'

export const API_ROOT = '/api/v1'

export class ApiError extends Error {
  constructor(
    readonly status: number,
    readonly body: ApiErrorBody,
    readonly url: string,
  ) {
    super(body.detail ?? `${status} from ${url}`)
    this.name = 'ApiError'
  }

  get isUnauthenticated(): boolean {
    return this.status === 401 || this.status === 403
  }

  /** A tenant you cannot see and a tenant that does not exist are the same
   *  response by design (invariant 3), so this cannot distinguish them. */
  get isMissing(): boolean {
    return this.status === 404
  }

  /** 503 and 429 both mean "later", and the backend sets Retry-After on them.
   *  Status 0 is a fetch that never got an answer, which is the same advice. */
  get isRetryable(): boolean {
    return this.status === 0 || this.status === 429 || this.status >= 500
  }
}

function csrfToken(): string {
  const match = document.cookie.match(/(?:^|;\s*)csrftoken=([^;]*)/)
  return match?.[1] ? decodeURIComponent(match[1]) : ''
}

export type QueryValue = string | number | boolean | null | undefined

export function buildQuery(params: Record<string, QueryValue>): string {
  const search = new URLSearchParams()
  for (const [key, value] of Object.entries(params)) {
    if (value === null || value === undefined || value === '') continue
    search.set(key, String(value))
  }
  const encoded = search.toString()
  return encoded ? `?${encoded}` : ''
}

interface RequestOptions {
  method?: 'GET' | 'POST' | 'PATCH' | 'DELETE'
  body?: unknown
  signal?: AbortSignal
}

export async function request<T>(path: string, options: RequestOptions = {}): Promise<T> {
  const method = options.method ?? 'GET'
  const headers: Record<string, string> = { Accept: 'application/json' }

  if (options.body !== undefined) {
    headers['Content-Type'] = 'application/json'
  }
  if (method !== 'GET') {
    headers['X-CSRFToken'] = csrfToken()
  }

  let response: Response
  try {
    response = await fetch(`${API_ROOT}${path}`, {
      method,
      headers,
      credentials: 'same-origin',
      signal: options.signal,
      body: options.body === undefined ? undefined : JSON.stringify(options.body),
    })
  } catch (caught) {
    if (caught instanceof DOMException && caught.name === 'AbortError') throw caught
    // A rejected fetch is the API being unreachable, and it must arrive at the
    // UI as the same kind of thing every other failure is -- a bare TypeError
    // escaping into a router guard white-screens the app.
    throw new ApiError(0, { detail: 'Could not reach the Tokenomics API.' }, path)
  }

  if (response.status === 204) return undefined as T

  const text = await response.text()
  let parsed: unknown = null
  if (text) {
    try {
      parsed = JSON.parse(text)
    } catch {
      // An HTML error page from a proxy in front of Django. Keep the status,
      // drop the markup -- rendering it would be an XSS invitation.
      parsed = { detail: `Unexpected non-JSON response (${response.status})` }
    }
  }

  if (!response.ok) {
    throw new ApiError(response.status, (parsed ?? {}) as ApiErrorBody, path)
  }
  return parsed as T
}

export const api = {
  get: <T>(path: string, signal?: AbortSignal) => request<T>(path, { signal }),
  post: <T>(path: string, body?: unknown, signal?: AbortSignal) =>
    request<T>(path, { method: 'POST', body: body ?? {}, signal }),
  /* Partial by definition: the policy endpoint leaves a field it was not sent
   * exactly as it was, so a screen editing one switch must send one switch. */
  patch: <T>(path: string, body: unknown, signal?: AbortSignal) =>
    request<T>(path, { method: 'PATCH', body, signal }),
}

/** Tenant-scoped path builder. Every analytics call goes through this so the
 *  slug can never end up in a query string by accident. */
export function orgPath(slug: string, suffix: string): string {
  return `/orgs/${encodeURIComponent(slug)}/${suffix.replace(/^\//, '')}`
}

export interface FocusExportUploaded {
  kind: 'uploaded'
  location: string
  key: string
  format: string
  rows: number
  bytesSize: number
}

export interface FocusExportDownload {
  kind: 'download'
  blob: Blob
  filename: string
  rows: number
}

export type FocusExportResult = FocusExportUploaded | FocusExportDownload

/** FOCUS export is the one endpoint whose response shape depends on server
 *  configuration rather than on anything the caller asked for: JSON with an
 *  object-storage location when `FOCUS_S3_*` is set, a raw CSV/Parquet body
 *  with `Content-Disposition` when it is not (`focus.views.FocusExportView`'s
 *  streamed-download fallback — object storage is optional in production).
 *  `request()` assumes every response is JSON, so this reads `Content-Type`
 *  itself instead of going through it. */
export async function exportFocus(
  slug: string,
  params: { start?: string; end?: string; virtual_currency?: boolean; format?: string },
): Promise<FocusExportResult> {
  const path = orgPath(slug, 'focus/export')
  const url = `${API_ROOT}${path}`
  let response: Response
  try {
    response = await fetch(url, {
      method: 'POST',
      credentials: 'same-origin',
      headers: {
        'Content-Type': 'application/json',
        Accept: 'application/json, text/csv, application/vnd.apache.parquet',
        'X-CSRFToken': csrfToken(),
      },
      body: JSON.stringify(params),
    })
  } catch {
    throw new ApiError(0, { detail: 'Could not reach the Tokenomics API.' }, path)
  }

  const contentType = response.headers.get('Content-Type') ?? ''

  if (!response.ok) {
    const text = await response.text()
    let body: ApiErrorBody
    try {
      body = JSON.parse(text) as ApiErrorBody
    } catch {
      body = { detail: `Export failed (${response.status})` }
    }
    throw new ApiError(response.status, body, path)
  }

  if (contentType.startsWith('application/json')) {
    const body = (await response.json()) as {
      location: string
      key: string
      format: string
      rows: number
      bytes: number
    }
    return {
      kind: 'uploaded',
      location: body.location,
      key: body.key,
      format: body.format,
      rows: body.rows,
      bytesSize: body.bytes,
    }
  }

  const disposition = response.headers.get('Content-Disposition') ?? ''
  const filename = disposition.match(/filename="([^"]+)"/)?.[1] ?? 'focus-export'
  const rows = Number(response.headers.get('X-Focus-Rows') ?? '0')
  const blob = await response.blob()
  return { kind: 'download', blob, filename, rows }
}
