"""scripts/validate-ixbrl.mjs: validate a generated iXBRL årsredovisning against the official taxonomy package using
Arelle (https://arelle.org): layer 2 of the validation stack (layer 1 = the preflight rules, layer 3 = Bolagsverket
`kontrollera`).

The taxonomy package follows the document's schemaRef: a K3 document (se/fr/gaap/k3/...) validates against
taxonomi-paket-2026-08-31.zip, the package the K3 registry is generated from; anything else against the 2024-09-12
package the K2 registry comes from. --package overrides.

Arelle discovery order:
  1. `arelleCmdLine` on PATH (pip install arelle-release)
  2. `python -m arelle.CntlrCmdLine`
  3. docker image `arelleproject/arelle` (mounts the file + taxonomy package)

Arelle is asked for inconsistent duplicate facts (--validateDuplicateFacts inconsistent): a concept tagged more than
once for the same context must state values that correspond, as the flerårsöversikt in tkr and the resultaträkning in
kronor must (TA §2.7.3).

Arelle also checks the sums of the taxonomy's calculation linkbase (--calc c11r, Calculations 1.1 rounding to nearest):
a total must equal its rows. The K3 entry point carries no calculation linkbase, so K3 sums go unchecked. The XBRL 2.1
mode (c10) skips the sums that take in a fact tagged twice, as nettoomsättning and resultat efter finansiella poster
are, and truncation (c11t) contradicts tkr figures rounded to the nearest thousand.

--no-calc leaves the sums out, for an ekonomisk förening's document. The product files that form on paper (the form's
ixbrl capability is off, and AR-DIGITAL-ENTITY in api.annual_report.eligibility), and the document, built on the
aktiebolag entry point, tags no rows under its bundet eget kapital.

Arelle itself exits 0 whatever it finds, so the log is read: any ERROR or CRITICAL message, any inconsistent duplicate
facts (which Arelle logs as a warning) and any INCONSISTENCY message (a sum that does not add up) fail the run (exit
1); other warnings are printed and pass. Exits 0 with a notice when Arelle isn't available (CI machines without it
shouldn't hard-fail), 2 on usage errors.
"""

import os
import re
import subprocess
from pathlib import Path

import typer

from api.cli.ledger.taxonomy_registry import K2_PACKAGE_ZIP, K3_AB_2021_10_31, TAXONOMI_DIR

K3_PACKAGE_ZIP = TAXONOMI_DIR / K3_AB_2021_10_31.package_file

USAGE = "Usage: uv run python -m api.cli closing validate-ixbrl <file.xhtml> [--package <taxonomy-package.zip>] [--no-calc]"
NOT_INSTALLED = (
  "Arelle is not installed: skipping schema validation.\nInstall with: pip install arelle-release  (or use the arelleproject/arelle docker image)."
)

_K3_SCHEMA_REF = re.compile(r"xbrl\.taxonomier\.se/se/fr/gaap/k3/")
_ERROR = re.compile(r"\[(ERROR|CRITICAL)\]")
# Logged as a warning: `[WARNING] [arelle:duplicateFacts] Duplicate fact set ...`.
_DUPLICATES = re.compile(r"\[[A-Z-]+\] \[arelle:duplicateFacts\]")
# Their own level: `[INCONSISTENCY] [calc11e:inconsistentCalculationUsingRounding] ...`.
_INCONSISTENCY = re.compile(r"\[INCONSISTENCY\]")


def default_package(document: str) -> Path:
  return K3_PACKAGE_ZIP if _K3_SCHEMA_REF.search(document) else K2_PACKAGE_ZIP


def arelle_args(file_path: str, package_path: str, *, no_calc: bool) -> list[str]:
  return [
    "--file",
    file_path,
    "--packages",
    package_path,
    "--validate",
    "--validateDuplicateFacts",
    "inconsistent",
    *([] if no_calc else ["--calc", "c11r"]),
    "--logLevel",
    "warning",
    "--logFormat",
    "[%(levelname)s] [%(messageCode)s] %(message)s",
  ]


def _available(command: list[str]) -> bool:
  try:
    return subprocess.run(command, capture_output=True, check=False).returncode == 0
  except OSError:
    return False


def arelle_command(file: Path, package: Path, *, no_calc: bool) -> tuple[list[str], str] | None:
  """The command that runs Arelle here and its label, or None when Arelle isn't available."""
  local = arelle_args(str(file), str(package), no_calc=no_calc)
  if _available(["arelleCmdLine", "--version"]):
    return ["arelleCmdLine", *local], "arelleCmdLine"
  if _available(["python", "-c", "import arelle"]):
    return ["python", "-m", "arelle.CntlrCmdLine", *local], "python -m arelle.CntlrCmdLine"
  if _available(["docker", "--version"]):
    mounts = ["-v", f"{file.parent}:/data", "-v", f"{package.parent}:/taxonomy"]
    # The image's entrypoint execs the command it is given, so Arelle is started the way the image's docs start it.
    mounted = arelle_args(f"/data/{file.name}", f"/taxonomy/{package.name}", no_calc=no_calc)
    return (
      ["docker", "run", "--rm", *mounts, "arelleproject/arelle", "python", "arelleCmdLine.py", *mounted],
      "docker image arelleproject/arelle",
    )
  return None


def run_arelle(command: list[str], label: str, *, file: Path, package: Path, no_calc: bool) -> int:
  """Run Arelle, echo its log, and turn ERROR/CRITICAL messages, inconsistent duplicate facts and INCONSISTENCY messages
  into exit 1."""
  typer.echo(f"Validating {file.name} against {package.name} with {label}{', sums not checked' if no_calc else ''} …")
  try:
    run = subprocess.run(command, capture_output=True, check=False)
  except OSError:
    return 1
  output = (run.stdout + run.stderr).decode("utf-8", errors="replace")
  if output.strip():
    typer.echo(output, nl=not output.endswith("\n"))
  lines = output.split("\n")
  errors = sum(1 for line in lines if _ERROR.match(line))
  duplicates = sum(1 for line in lines if _DUPLICATES.match(line))
  inconsistencies = sum(1 for line in lines if _INCONSISTENCY.match(line))
  if run.returncode != 0:
    return 1
  if errors or duplicates or inconsistencies:
    typer.echo(
      f"Arelle reported {errors} error(s), {duplicates} set(s) of inconsistent duplicate facts and {inconsistencies} inconsistency(ies).",
      err=True,
    )
    return 1
  typer.echo("Arelle: no errors.")
  return 0


def validate(file_arg: str | None, package_arg: str | None, *, no_calc: bool) -> int:
  """The script's run; returns its exit code."""
  if not file_arg or package_arg == "":
    typer.echo(USAGE, err=True)
    return 2
  file = Path(os.path.abspath(file_arg))
  if not file.exists():
    typer.echo(f"File not found: {file}", err=True)
    return 2
  package = Path(os.path.abspath(package_arg)) if package_arg else default_package(file.read_text(encoding="utf-8", errors="replace"))
  if not package.exists():
    typer.echo(f"Taxonomy package missing: {package}", err=True)
    return 2
  found = arelle_command(file, package, no_calc=no_calc)
  if found is None:
    typer.echo(NOT_INSTALLED)
    return 0
  command, label = found
  return run_arelle(command, label, file=file, package=package, no_calc=no_calc)
