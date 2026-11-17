"""Port of src/app/api/extensions/enable-banking/callback/__tests__/finalize-page.test.ts (1): the bank popup hands the
outcome URL to its opener and closes.

The TS ran the redirect chunk's inline script in a node:vm context with a stubbed window. Here the script is run the
same way under Node when it is installed (the repo's toolchain); without Node the case checks the script text the
behavior rests on.
"""

import json
import re
import shutil
import subprocess

import pytest
from api.open_banking.finalize_page import render_finalize_redirect

_VM_RUNNER = """
const { runInNewContext } = require('node:vm')
const script = process.argv[1]
const calls = { postMessage: [], close: 0, replace: [] }
runInNewContext(script, { URL, window: {
  opener: { closed: false, postMessage: (...a) => calls.postMessage.push(a) },
  close: () => { calls.close++ },
  location: { origin: 'https://app.example', replace: (u) => calls.replace.push(u) },
} })
process.stdout.write(JSON.stringify(calls))
"""


@pytest.mark.parametrize("url", ["/settings/banking?select_accounts=connection-1", "https://app.example/settings/banking?select_accounts=connection-1"])
def test_posts_the_url_to_the_opener_and_closes_the_popup(url: str) -> None:
  html = render_finalize_redirect(url, "test-nonce")
  found = re.search(r"<script[^>]*>([\s\S]*?)</script>", html)
  assert found
  script = found.group(1)
  node = shutil.which("node")
  if node is None:
    assert f"var url = {json.dumps(url)};" in script
    assert "window.opener.postMessage({ type: 'enable-banking-connected', url: url }, new URL(url, window.location.origin).origin);" in script
    assert script.index("window.close();") < script.index("return;") < script.index("window.location.replace(url);")
    return
  out = subprocess.run([node, "-e", _VM_RUNNER, script], capture_output=True, text=True, check=True, timeout=30)
  calls = json.loads(out.stdout)
  assert calls["postMessage"] == [[{"type": "enable-banking-connected", "url": url}, "https://app.example"]]
  assert calls["close"] == 1
  assert calls["replace"] == []
