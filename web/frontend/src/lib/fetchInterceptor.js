import { getCsrfToken } from '../apiFetch'

// Save raw fetch BEFORE the CSRF interceptor so the logger can flush without
// going through the interceptor (avoids wrapper on /api/logs/frontend).
window.__maRawFetch = window.fetch

// Intercept all fetch() calls to inject the anti-CSRF header automatically.
// L'auth est portée par le cookie HttpOnly (B3) envoyé par le navigateur ;
// le double-submit ma_csrf protège les requêtes mutatives.
const _originalFetch = window.fetch

// Le jeton anti-CSRF ne part QUE vers l'API de cette origine. L'ancien test
// (« l'URL contient /api/ ») l'aurait joint à https://ailleurs/api/x.
function isSameOriginApi(url) {
  try {
    const target = new URL(url, window.location.href)
    return target.origin === window.location.origin && target.pathname.startsWith('/api/')
  } catch {
    return false
  }
}

window.fetch = function(url, options = {}) {
  if (typeof url === 'string' && isSameOriginApi(url)) {
    const csrf = getCsrfToken()
    const headers = new Headers(options.headers || {})
    if (csrf && !headers.has('X-CSRF-Token')) {
      headers.set('X-CSRF-Token', csrf)
    }
    options = { credentials: 'same-origin', ...options, headers }
  }
  return _originalFetch.call(this, url, options)
}
