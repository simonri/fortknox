"""scripts/validate-ixbrl.mjs as `api.cli closing validate-ixbrl`, with stand-ins for Arelle and docker on PATH.
Accounted had no test of the script."""

from pathlib import Path
from typing import Any

import pytest
from api.cli.closing import app
from api.cli.closing.validate_ixbrl import K2_PACKAGE_ZIP, K3_PACKAGE_ZIP
from typer.testing import CliRunner

K3_REF = "http://xbrl.taxonomier.se/se/fr/gaap/k3/ar-ab/2021-10-31/x.xsd"
K2_REF = "http://xbrl.taxonomier.se/se/fr/gaap/k2-all/ab/2024-09-12/x.xsd"


class Bench:
  """A directory that is the whole PATH, holding the commands a case installs; each prints its arguments' log."""

  def __init__(self, root: Path) -> None:
    self.bin = root / "bin"
    self.bin.mkdir()
    self.argv = root / "argv"
    self.document = root / "arsredovisning.xhtml"
    self.document.write_text(K2_REF)

  def install(self, name: str, log: str = "", *, code: int = 0) -> None:
    command = self.bin / name
    command.write_text(f"""#!/bin/sh
case "$1" in --version|-c) exit 0;; esac
printf '%s\\n' "$@" > '{self.argv}'
printf '%s' '{log}' >&2
exit {code}
""")
    command.chmod(0o755)

  def args(self) -> list[str]:
    return self.argv.read_text().splitlines()

  def run(self, *args: str) -> Any:
    return CliRunner().invoke(app, ["validate-ixbrl", *args])


@pytest.fixture
def bench(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Bench:
  b = Bench(tmp_path)
  monkeypatch.setenv("PATH", str(b.bin))
  return b


def test_the_committed_taxonomy_packages_exist() -> None:
  assert K2_PACKAGE_ZIP.is_file()
  assert K3_PACKAGE_ZIP.is_file()


def test_skips_with_exit_0_when_arelle_is_not_available(bench: Bench) -> None:
  result = bench.run(str(bench.document))
  assert result.exit_code == 0
  assert "Arelle is not installed: skipping schema validation." in result.output


@pytest.mark.parametrize(("ref", "package"), [(K2_REF, K2_PACKAGE_ZIP), (K3_REF, K3_PACKAGE_ZIP)])
def test_the_package_follows_the_documents_schema_ref(bench: Bench, ref: str, package: Path) -> None:
  bench.install("arelleCmdLine")
  bench.document.write_text(ref)
  result = bench.run(str(bench.document))
  assert result.exit_code == 0
  assert f"Validating arsredovisning.xhtml against {package.name} with arelleCmdLine …" in result.output
  assert "Arelle: no errors." in result.output
  assert bench.args() == [
    *["--file", str(bench.document), "--packages", str(package), "--validate", "--validateDuplicateFacts", "inconsistent"],
    *["--calc", "c11r", "--logLevel", "warning", "--logFormat", "[%(levelname)s] [%(messageCode)s] %(message)s"],
  ]


def test_package_and_no_calc_flags(bench: Bench) -> None:
  bench.install("arelleCmdLine")
  own = bench.document.with_name("own.zip")
  own.write_bytes(b"")
  result = bench.run("--package", str(own), "--no-calc", str(bench.document))
  assert result.exit_code == 0
  assert "against own.zip with arelleCmdLine, sums not checked …" in result.output
  assert "--calc" not in bench.args()
  assert str(own) in bench.args()


@pytest.mark.parametrize(
  ("log", "code", "summary"),
  [
    ("[ERROR] [xbrl.4.6.4] bad", 1, "1 error(s), 0 set(s) of inconsistent duplicate facts and 0 inconsistency(ies)."),
    ("[CRITICAL] [x] a\n[ERROR] [y] b\n", 1, "2 error(s), 0 set(s)"),
    ("[WARNING] [arelle:duplicateFacts] Duplicate fact set x", 1, "0 error(s), 1 set(s)"),
    ("[INCONSISTENCY] [calc11e:inconsistentCalculationUsingRounding] x", 1, "0 set(s) of inconsistent duplicate facts and 1 inconsistency(ies)."),
    ("[WARNING] [other] see [ERROR] above", 0, "Arelle: no errors."),
  ],
)
def test_the_log_decides_the_exit_code(bench: Bench, log: str, code: int, summary: str) -> None:
  bench.install("arelleCmdLine", log)
  result = bench.run(str(bench.document))
  assert result.exit_code == code
  assert log.strip() in result.output
  assert summary in result.output


def test_a_failing_arelle_fails_the_run(bench: Bench) -> None:
  bench.install("arelleCmdLine", code=3)
  assert bench.run(str(bench.document)).exit_code == 1


def test_falls_back_to_the_python_module_then_docker(bench: Bench) -> None:
  bench.install("docker")
  result = bench.run(str(bench.document))
  assert "with docker image arelleproject/arelle …" in result.output
  args = bench.args()
  assert args[:8] == ["run", "--rm", "-v", f"{bench.document.parent}:/data", "-v", f"{K2_PACKAGE_ZIP.parent}:/taxonomy", "arelleproject/arelle", "python"]
  assert args[8:13] == ["arelleCmdLine.py", "--file", "/data/arsredovisning.xhtml", "--packages", f"/taxonomy/{K2_PACKAGE_ZIP.name}"]

  bench.install("python")
  assert "with python -m arelle.CntlrCmdLine …" in bench.run(str(bench.document)).output
  assert bench.args()[:3] == ["-m", "arelle.CntlrCmdLine", "--file"]


@pytest.mark.parametrize(
  ("args", "message"),
  [
    ([], "Usage: "),
    (["missing.xhtml"], "File not found: "),
    (["{document}", "--package", "missing.zip"], "Taxonomy package missing: "),
  ],
)
def test_usage_errors_exit_2(bench: Bench, args: list[str], message: str) -> None:
  result = bench.run(*(a.format(document=bench.document) for a in args))
  assert result.exit_code == 2
  assert message in result.output
