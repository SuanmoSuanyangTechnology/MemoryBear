export function beginCheckout() {
  return Array.from(crypto.getRandomValues(new Uint8Array(16)), (byte) => byte.toString(16).padStart(2, '0')).join('')
}

// Keep only opaque checkout keys, never the payer or bank voucher.
const pending = new Map<string, string>()

export function pendingOrder(checkout: string) {
  try {
    return sessionStorage.getItem(checkout) ?? pending.get(checkout)
  } catch {
    return pending.get(checkout)
  }
}

export function markPending(checkout: string, key?: string) {
  if (key) pending.set(checkout, key)
  else pending.delete(checkout)
  try {
    if (key) sessionStorage.setItem(checkout, key)
    else sessionStorage.removeItem(checkout)
  } catch {
    // In-memory protection still works when browser storage is disabled.
  }
}

export function isDefiniteRejection(error: unknown) {
  if (!error || typeof error !== 'object') return false
  const { response, code } = error as { response?: { status?: number }; code?: unknown }
  const status = response?.status ?? code
  return typeof status === 'number' && [400, 401, 403, 404, 422, 429, 10001].includes(status)
}
