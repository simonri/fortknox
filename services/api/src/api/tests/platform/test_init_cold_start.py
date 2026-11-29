"""ensure_initialized from a cold interpreter (Fortknox-only, no TS counterpart): it is the public startup function, so
it must not depend on api.app or the worker having loaded the routers and jobs first. Each case runs in a fresh
subprocess, since this test process has long since imported the whole package."""

import os
import subprocess
import sys

import pytest


def run_cold(code: str) -> subprocess.CompletedProcess[str]:
  return subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env={**os.environ, "FORTKNOX_ENV": "testing"}, timeout=120)


class TestEnsureInitializedColdStart:
  def test_initializes_in_a_fresh_interpreter(self) -> None:
    done = run_cold("from api.common.init import ensure_initialized; ensure_initialized(); print('initialized')")
    assert done.returncode == 0, done.stderr
    assert done.stdout.strip().splitlines()[-1] == "initialized"

  @pytest.mark.parametrize("module", ["api.invoices.payment_accounts", "api.invoices.payment_rows", "api.invoices.transports"])
  def test_the_invoicing_modules_init_reaches_import_cold(self, module: str) -> None:
    done = run_cold(f"import {module}")
    assert done.returncode == 0, done.stderr
