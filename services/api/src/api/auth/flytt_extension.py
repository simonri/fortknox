"""The browser extension "Flytta till Accounted" (port of src/lib/auth/flytt-extension.ts): Accounted's own tool that
moves a company's books and documents out of Fortnox from the user's own logged-in browser, and writes them through
the MCP endpoint as that user.

A Chrome extension's id is fixed by the public key in its manifest, so the id below is the same for everyone who
loads this build (the beta build, handed out as a folder). A Chrome Web Store listing gets an id of its own: add it
here when the listing exists, and remove the beta id once nobody runs it.

Two doors read these values, and nothing else may: the MCP endpoint's Origin check, so the extension's page may call
the endpoint without hiding where it comes from (a valid key is still required), and the OAuth redirect allowlist, so
the extension can sign in instead of taking a pasted API key (Chrome delivers https://<id>.chromiumapp.org/ only to
the extension with that id, and the code is PKCE-bound like every other).
"""

FLYTT_EXTENSION_ID = "ooeaogbjfhciekiidjaehikcbccomkmj"

# The Origin header Chrome sends from the extension's own pages.
FLYTT_EXTENSION_ORIGIN = f"chrome-extension://{FLYTT_EXTENSION_ID}"

# What chrome.identity.getRedirectURL() answers for the extension.
FLYTT_EXTENSION_REDIRECT_URI = f"https://{FLYTT_EXTENSION_ID}.chromiumapp.org/"
