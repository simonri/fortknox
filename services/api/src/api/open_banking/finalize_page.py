"""Interim "finalizing" page for the Enable Banking OAuth callback (port of
src/app/api/extensions/enable-banking/callback/finalize-page.ts, banking.api.01).

The callback has seconds of server work between the bank's redirect and our own (session exchange, account
mirroring, audit events). A 307 would leave a blank tab for that window, which reads as a failed connection and
provokes retries. The route streams this page in two chunks: render_finalize_shell (flushed at once: spinner and
"Slutför anslutningen") and render_finalize_redirect (when the work is done: script, meta refresh and a fallback
link). Standalone HTML, Swedish-only; every inline <script> carries the request's CSP nonce.
"""

import json

from api.mailer.user_text import escape_html


def render_finalize_shell(bank_name: str | None, csp_nonce: str) -> str:
  """Opening chunk: document head, styles, spinner and heading, and a watchdog that reveals an escape hatch after
  30 s. Deliberately does NOT close <body>: the redirect chunk does."""
  heading = f"Slutf&ouml;r anslutningen till {escape_html(bank_name)}&hellip;" if bank_name else "Slutf&ouml;r bankanslutningen&hellip;"
  return f"""<!DOCTYPE html>
<html lang="sv">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <meta name="robots" content="noindex, nofollow">
  <meta name="color-scheme" content="light">
  <title>Slutf&ouml;r bankanslutningen</title>
  <style>
    :root {{
      --bg: hsl(0 0% 100%);
      --border: hsl(45 5% 85%);
      --fg: hsl(0 0% 9%);
      --fg-muted: hsl(0 0% 40%);
      --fg-faint: hsl(0 0% 55%);
      --warm-accent: hsl(38 45% 52%);
    }}
    * {{ margin: 0; padding: 0; box-sizing: border-box; }}
    html {{ -webkit-text-size-adjust: 100%; }}
    body {{
      font-family: 'Geist', -apple-system, system-ui, 'Segoe UI', sans-serif;
      background: var(--bg);
      color: var(--fg);
      display: flex;
      flex-direction: column;
      align-items: center;
      justify-content: center;
      min-height: 100vh;
      padding: 2rem 1.5rem;
      font-size: 14px;
      line-height: 1.5;
      -webkit-font-smoothing: antialiased;
      -moz-osx-font-smoothing: grayscale;
    }}
    main {{
      display: flex;
      flex-direction: column;
      align-items: center;
      text-align: center;
      max-width: 26rem;
    }}
    .spinner {{
      width: 28px;
      height: 28px;
      border: 2px solid var(--border);
      border-top-color: var(--fg);
      border-radius: 50%;
      animation: spin 0.8s linear infinite;
      margin-bottom: 1.5rem;
    }}
    @keyframes spin {{ to {{ transform: rotate(360deg); }} }}
    @media (prefers-reduced-motion: reduce) {{
      /* Keep a slow spin: a frozen spinner reads as a hung page. */
      .spinner {{ animation-duration: 2.5s; }}
    }}
    .eyebrow {{
      display: inline-flex;
      align-items: center;
      gap: 0.375rem;
      font-size: 0.6875rem;
      font-weight: 500;
      text-transform: uppercase;
      letter-spacing: 0.08em;
      color: var(--fg-faint);
      margin-bottom: 0.875rem;
    }}
    .eyebrow::before {{
      content: "";
      width: 6px;
      height: 6px;
      border-radius: 50%;
      background: var(--warm-accent);
    }}
    h1 {{
      font-family: 'Hedvig Letters Serif', Georgia, 'Times New Roman', serif;
      font-size: 1.625rem;
      font-weight: 400;
      letter-spacing: -0.018em;
      line-height: 1.15;
      margin-bottom: 0.625rem;
    }}
    .lede {{
      font-size: 0.875rem;
      color: var(--fg-muted);
      line-height: 1.55;
    }}
    .slow {{
      margin-top: 1.5rem;
      font-size: 0.8125rem;
      color: var(--fg-muted);
      line-height: 1.55;
    }}
    .slow[hidden] {{ display: none; }}
    a {{ color: var(--fg); text-decoration: underline; text-underline-offset: 2px; }}
    .fallback {{ margin-top: 1.25rem; font-size: 0.8125rem; }}
  </style>
</head>
<body>
  <main role="main" aria-busy="true">
    <div class="spinner" aria-hidden="true"></div>
    <div class="eyebrow">Bankanslutning</div>
    <h1>{heading}</h1>
    <p class="lede">Vi bekr&auml;ftar anslutningen och h&auml;mtar dina konton fr&aring;n banken. Du skickas vidare automatiskt.</p>
    <p class="slow" id="slow-notice" hidden>
      Det tar l&auml;ngre tid &auml;n vanligt. V&auml;nta g&auml;rna kvar en stund till,
      eller <a href="/settings/banking">g&aring; till bankinst&auml;llningarna</a>.
    </p>
  </main>
  <script nonce="{escape_html(csp_nonce)}">
    setTimeout(function () {{
      var el = document.getElementById('slow-notice');
      if (el) el.hidden = false;
    }}, 30000);
  </script>
"""


def _js_string(value: str) -> str:
  """JSON.stringify of a string (no ASCII escaping beyond what JSON requires)."""
  return json.dumps(value, ensure_ascii=False)


def render_finalize_redirect(url: str, csp_nonce: str) -> str:
  """Closing chunk: navigates to `url` the instant it arrives (location.replace, a meta refresh for no-JS, and a
  visible link). Opened as a popup by the onboarding journey, it hands the outcome URL to the opener and closes."""
  # <-escape so a "</script>" sequence can never terminate the block early.
  js_url = _js_string(url).replace("<", "\\u003c")
  nonce = escape_html(csp_nonce)
  return f"""  <script nonce="{nonce}">(function () {{
    var url = {js_url};
    try {{
      if (window.opener && !window.opener.closed) {{
        window.opener.postMessage({{ type: 'enable-banking-connected', url: url }}, new URL(url, window.location.origin).origin);
        window.close();
        return;
      }}
    }} catch (e) {{}}
    window.location.replace(url);
  }})();</script>
  <noscript><meta http-equiv="refresh" content="0;url={escape_html(url)}"></noscript>
  <div class="fallback"><a href="{escape_html(url)}">Klicka h&auml;r om du inte skickas vidare automatiskt</a></div>
</body>
</html>
"""
