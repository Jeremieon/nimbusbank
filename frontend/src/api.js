const BASE = '/api'

function authHeader() {
  const token = localStorage.getItem('nimbus_access_token')
  return token ? { Authorization: `Bearer ${token}` } : {}
}

async function request(path, options = {}) {
  const res = await fetch(`${BASE}${path}`, {
    credentials: 'include',
    headers: { 'Content-Type': 'application/json', ...authHeader(), ...(options.headers || {}) },
    ...options,
  })
  const contentType = res.headers.get('content-type') || ''
  const data = contentType.includes('application/json') ? await res.json().catch(() => ({})) : await res.text()
  if (!res.ok) {
    throw new Error((data && data.detail) || 'Request failed')
  }
  return data
}

// Authenticated file download. A plain <a href> or window.open() is a browser
// navigation: it carries cookies but NOT the Authorization header, so any route
// guarded by get_current_user answers 401 "Missing bearer token". Fetch the
// bytes with the header attached instead, then hand the browser a blob URL so
// the file still lands in the Downloads folder (and still crosses the gateway
// as a normal response, so F5 XC file-type / malware policy still inspects it).
async function downloadFile(path, fallbackName = 'download') {
  const res = await fetch(`${BASE}${path}`, {
    credentials: 'include',
    headers: { ...authHeader() },
  })
  if (!res.ok) {
    const contentType = res.headers.get('content-type') || ''
    const data = contentType.includes('application/json') ? await res.json().catch(() => ({})) : await res.text()
    throw new Error((data && data.detail) || (typeof data === 'string' && data) || 'Download failed')
  }
  // Prefer the filename the service put in Content-Disposition.
  const disposition = res.headers.get('content-disposition') || ''
  const match = /filename\*?=(?:UTF-8'')?"?([^";]+)"?/i.exec(disposition)
  const name = match ? decodeURIComponent(match[1]) : fallbackName
  const blob = await res.blob()
  const url = URL.createObjectURL(blob)
  const a = document.createElement('a')
  a.href = url
  a.download = name
  document.body.appendChild(a)
  a.click()
  a.remove()
  // Give the browser a moment to start the save before dropping the blob.
  setTimeout(() => URL.revokeObjectURL(url), 10000)
}

// auth-service — routes are bare (no /auth prefix on the service side); the
// gateway's /api/auth/ location strips the prefix back off before proxying.
export const auth = {
  register: (payload) => request('/auth/register', { method: 'POST', body: JSON.stringify(payload) }),
  login: (payload) => request('/auth/login', { method: 'POST', body: JSON.stringify(payload) }),
  verifyOtp: (payload) => request('/auth/login/otp/verify', { method: 'POST', body: JSON.stringify(payload) }),
  verifyTotp: (payload) => request('/auth/login/totp/verify', { method: 'POST', body: JSON.stringify(payload) }),
  refresh: () => request('/auth/token/refresh', { method: 'POST' }),
  me: () => request('/auth/me'),
  forgotPassword: ({ email }) => request('/auth/password/forgot', { method: 'POST', body: JSON.stringify({ email }) }),
  resetPassword: ({ token, new_password }) => request('/auth/password/reset', { method: 'POST', body: JSON.stringify({ token, new_password }) }),
  // PATCH /me is deliberately mass-assignable — the payload can include `role`
  // and elevate the caller (see auth-service main.py).
  updateProfile: (payload) => request('/auth/me', { method: 'PATCH', body: JSON.stringify(payload) }),
  changePassword: ({ current_password, new_password }) =>
    request('/auth/password/change', { method: 'POST', body: JSON.stringify({ current_password, new_password }) }),
}

// Real TOTP (Google Authenticator) second factor — opt-in via the Security
// page, alongside the weak echoed 4-digit OTP.
export const totp = {
  status: () => request('/auth/totp/status'),
  enroll: () => request('/auth/totp/enroll', { method: 'POST' }),
  confirm: (code) => request('/auth/totp/confirm', { method: 'POST', body: JSON.stringify({ code }) }),
  disable: () => request('/auth/totp/disable', { method: 'POST' }),
}

// accounts-service — every route already starts with /accounts on the
// service side, so the full gateway path is /api/accounts/accounts/... .
export const accounts = {
  list: () => request('/accounts/accounts'),
  get: (id) => request(`/accounts/accounts/${id}`),
  update: (id, payload) => request(`/accounts/accounts/${id}`, { method: 'PATCH', body: JSON.stringify(payload) }),
  search: (q) => request(`/accounts/accounts/search?q=${encodeURIComponent(q)}`),
  statementUrl: (id, file) => `${BASE}/accounts/accounts/${id}/statement?file=${encodeURIComponent(file || 'statement.csv')}`,
  downloadStatement: (id, file) =>
    downloadFile(
      `/accounts/accounts/${id}/statement?file=${encodeURIComponent(file || 'statement.csv')}`,
      file || `statement-${id}.csv`,
    ),
  linkExternal: (payload) => request('/accounts/accounts/link-external', { method: 'POST', body: JSON.stringify(payload) }),
}

// transfers-service — same pattern: routes start with /transfers already.
export const transfers = {
  create: (payload) => request('/transfers/transfers', { method: 'POST', body: JSON.stringify(payload) }),
  list: (accountId) => request(`/transfers/transfers?account_id=${accountId}`),
  adminOverride: (payload) => request('/transfers/transfers/admin-override', { method: 'POST', body: JSON.stringify(payload) }),
}

// kyc-service — routes start with /kyc already, so the full gateway path is
// /api/kyc/kyc/... .
export const kyc = {
  // Multipart upload: build a FormData body and send ONLY the Authorization
  // header — do NOT set Content-Type manually, or the browser won't add the
  // multipart boundary. This bypasses the shared JSON `request` helper.
  uploadDocument: async (docType, file) => {
    const fd = new FormData()
    fd.append('doc_type', docType)
    fd.append('file', file)
    const res = await fetch(`${BASE}/kyc/kyc/upload`, {
      method: 'POST',
      credentials: 'include',
      headers: { ...authHeader() },
      body: fd,
    })
    const data = await res.json().catch(() => ({}))
    if (!res.ok) throw new Error((data && data.detail) || 'Upload failed')
    return data
  },
  list: () => request('/kyc/kyc/documents'),
  get: (id) => request(`/kyc/kyc/${id}`),
  // Kept for reference / direct curl testing, but the UI must use download()
  // below: a bare link sends no Authorization header.
  downloadUrl: (id) => `${BASE}/kyc/kyc/${id}/download`,
  download: (id, filename) => downloadFile(`/kyc/kyc/${id}/download`, filename || `kyc-document-${id}`),
  pending: () => request('/kyc/kyc/pending'),
  review: (id, status) => request(`/kyc/kyc/${id}/review`, { method: 'POST', body: JSON.stringify({ status }) }),
}

// support-service — routes start with /tickets already, so the full gateway
// path is /api/support/tickets/... .
export const support = {
  createTicket: (payload) => request('/support/tickets', { method: 'POST', body: JSON.stringify(payload) }),
  listMine: () => request('/support/tickets'),
  listAll: () => request('/support/tickets/all'),
  getTicket: (id) => request(`/support/tickets/${id}`),
  postMessage: (id, payload) => request(`/support/tickets/${id}/messages`, { method: 'POST', body: JSON.stringify(payload) }),
}

// cards-service — routes start with /cards already, so the full gateway path
// is /api/cards/cards/... . `get(id)` returns the FULL PAN + CVV (the exposure);
// `listMine()` returns the masked, bank-like view.
export const cards = {
  issue: (payload) => request('/cards/cards', { method: 'POST', body: JSON.stringify(payload) }),
  listMine: () => request('/cards/cards'),
  get: (id) => request(`/cards/cards/${id}`),
  update: (id, payload) => request(`/cards/cards/${id}`, { method: 'PATCH', body: JSON.stringify(payload) }),
  freeze: (id) => request(`/cards/cards/${id}/freeze`, { method: 'POST' }),
  unfreeze: (id) => request(`/cards/cards/${id}/unfreeze`, { method: 'POST' }),
}

// admin-service — the ops console. Its routes are /admin/traffic and
// /admin/overview, so the full gateway path keeps the double segment:
// /api/admin/admin/traffic . (/ingest is an internal service-to-service sink
// and is intentionally NOT exposed here.)
export const admin = {
  traffic: () => request('/admin/admin/traffic'),
  overview: () => request('/admin/admin/overview'),
}
