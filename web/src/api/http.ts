export function errorMessage(err: unknown, fallback?: string): string {
  if (err instanceof Error) return err.message
  return fallback ?? String(err)
}

export async function parseApiErrorDetail(
  response: Response,
  fallback?: string,
): Promise<{ message: string; errorCode: string }> {
  const defaultMessage = fallback ?? `${response.status} ${response.statusText}`
  try {
    const body = (await response.json()) as {
      detail?: string | { message?: unknown; error_code?: unknown }
    } | null
    const detail = body?.detail
    if (typeof detail === 'string') return { message: detail, errorCode: '' }
    if (detail && typeof detail === 'object') {
      const errorCode = detail.error_code ? String(detail.error_code) : ''
      const message = detail.message
        ? String(detail.message)
        : (errorCode || defaultMessage)
      return { message, errorCode }
    }
  } catch {
    return { message: defaultMessage, errorCode: '' }
  }
  return { message: defaultMessage, errorCode: '' }
}

export async function parseApiError(response: Response): Promise<string> {
  return (await parseApiErrorDetail(response)).message
}

export async function jsonRequest<T>(input: string, init?: RequestInit): Promise<T> {
  const response = await fetch(input, {
    headers: { 'Content-Type': 'application/json' },
    ...init,
  })
  if (!response.ok) throw new Error(await parseApiError(response))
  return (await response.json()) as T
}
