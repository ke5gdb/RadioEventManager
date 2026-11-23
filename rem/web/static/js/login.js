const form = document.getElementById('f');
const err = document.getElementById('err');

function nextUrl() {
  const n = new URLSearchParams(location.search).get('next');
  // Only same-origin paths, never protocol-relative (//host) or backslash tricks.
  return n && n.startsWith('/') && !n.startsWith('//') && !n.includes('\\') ? n : '/';
}

form.addEventListener('submit', async (e) => {
  e.preventDefault();
  err.textContent = '';
  const data = Object.fromEntries(new FormData(form));
  try {
    const r = await fetch('/api/auth/login', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(data),
    });
    if (r.ok) { location.href = nextUrl(); return; }
    err.textContent = r.status === 401 ? 'Invalid callsign or password.' : 'Login failed.';
  } catch {
    err.textContent = 'Cannot reach the server.';
  }
});
