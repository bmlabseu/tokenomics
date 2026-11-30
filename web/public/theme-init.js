// Applied before first paint. Without it a pinned-dark user gets a white
// flash on every hard load, which on a dashboard is genuinely unpleasant.
try {
  const stored = localStorage.getItem('tokenomics.theme')
  if (stored === 'light' || stored === 'dark') {
    document.documentElement.setAttribute('data-theme', stored)
  }
} catch {
  // localStorage can throw (private browsing, disabled storage); a themeless
  // first paint is fine, breaking the page is not.
}
