export class ApiError extends Error {
  constructor(status, message) {
    super(message)
    this.status = status
  }
}

// Fired when the server says the sign-in is gone, so the app can show the sign-in page.
export const SIGNED_OUT_EVENT = 'planner:signed-out'

/** The server's reason as text. Validation errors come as a list with one entry per field. */
function detailText(detail) {
  if (!Array.isArray(detail)) return typeof detail === 'string' ? detail : JSON.stringify(detail)
  return detail
    .map((d) => {
      const field = (d.loc || []).filter((part) => part !== 'body' && part !== 'query').join(' ').replaceAll('_', ' ')
      return field ? `${field}: ${d.msg}` : d.msg
    })
    .join('; ')
}

export async function apiFetch(path, options = {}) {
  const opts = {
    credentials: 'same-origin',
    headers: {
      'Content-Type': 'application/json',
      ...(options.headers || {})
    },
    ...options
  }
  let res
  try {
    res = await fetch(path, opts)
  } catch (_) {
    throw new ApiError(0, "Can't reach the planner. Check your connection and try again.")
  }
  if (!res.ok) {
    let detail = `Request failed (${res.status})`
    try {
      const data = await res.json()
      if (data.detail) detail = detailText(data.detail)
    } catch (_) {}
    if (res.status === 401 && !path.startsWith('/api/auth/')) {
      window.dispatchEvent(new Event(SIGNED_OUT_EVENT))
    }
    throw new ApiError(res.status, detail)
  }
  if (res.status === 204) return null
  return res.json()
}
