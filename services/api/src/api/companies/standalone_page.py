"""The standalone HTML pages served outside the web app (src/lib/branding: standalone-page-css.ts,
popup-outcome-page.ts).

STANDALONE_HEADING_CSS is the heading type of those pages (the bank-connection finish page, the MCP authorize page):
they cannot read the app's stylesheet, so this one copy keeps them alike (a quiet 12px label above an Inter 500 title,
sentence case). STANDALONE_FRAME_CSS is the frame of the centred ones: the reset, the warm page and one centred
column. Each page declares the tokens it reads (--bg, --fg, --fg-muted, --warm-accent).
"""

from dataclasses import dataclass

STANDALONE_HEADING_CSS = """
    .eyebrow {
      display: inline-flex;
      align-items: center;
      gap: 0.375rem;
      font-size: 0.75rem;
      font-weight: 500;
      color: var(--fg-muted);
      margin-bottom: 0.875rem;
    }
    .eyebrow::before {
      content: "";
      width: 6px;
      height: 6px;
      border-radius: 50%;
      background: var(--warm-accent);
    }
    h1 {
      font-size: 1.25rem;
      font-weight: 500;
      letter-spacing: -0.006em;
      line-height: 1.15;
      color: var(--fg);
      margin-bottom: 0.625rem;
    }
"""

STANDALONE_FRAME_CSS = """* { margin: 0; padding: 0; box-sizing: border-box; }
    html { -webkit-text-size-adjust: 100%; }
    body {
      font-family: Inter, -apple-system, system-ui, 'Segoe UI', sans-serif;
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
    }
    main {
      display: flex;
      flex-direction: column;
      align-items: center;
      text-align: center;
      max-width: 26rem;
    }"""


@dataclass(frozen=True)
class PopupOutcomePage:
  """The page a sign-in popup lands on when the provider sends it back: one heading, the sentence that says what
  happened, and a quiet line under it. `script` is the caller's own (the message to the opener and the navigation a
  page without an opener makes) and runs under `csp_nonce`, the only inline script the CSP lets run. The page never
  closes itself: whether the window closes is the caller's script's call."""

  title: str
  note: str
  script: str
  csp_nonce: str
  message: str | None = None
  """What happened, in one or two sentences. Left out when the title says it all."""


def _escape_text(value: str) -> str:
  return value.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def render_popup_outcome_page(page: PopupOutcomePage) -> str:
  nonce = _escape_text(page.csp_nonce).replace('"', "&quot;")
  message = f'\n    <p class="lede">{_escape_text(page.message)}</p>' if page.message else ""
  title = _escape_text(page.title)
  note = _escape_text(page.note)
  script = page.script
  return f"""<!DOCTYPE html>
<html lang="sv">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <meta name="robots" content="noindex, nofollow">
  <meta name="color-scheme" content="light">
  <title>{title}</title>
  <style>
    :root {{
      --bg: hsl(43 26% 95%);
      --fg: hsl(38 21% 7%);
      --fg-muted: hsl(40 3% 44%);
      --warm-accent: hsl(38 45% 52%);
    }}
    {STANDALONE_FRAME_CSS}
    {STANDALONE_HEADING_CSS}
    .lede {{ font-size: 0.875rem; line-height: 1.55; }}
    .note {{ margin-top: 0.75rem; font-size: 0.8125rem; color: var(--fg-muted); line-height: 1.55; }}
  </style>
</head>
<body>
  <script nonce="{nonce}">{script}</script>
  <main role="main">
    <h1>{title}</h1>{message}
    <p class="note">{note}</p>
  </main>
</body>
</html>
"""
