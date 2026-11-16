#!/usr/bin/env python3
"""Copy Accounted's message catalogs into apps/web/src/messages with Fortknox branding (web_shell.web.04/.05).

  python3 docs/port/tools/port_messages.py en          # writes apps/web/src/messages/en.json
  python3 docs/port/tools/port_messages.py sv --check  # exits 1 if the committed catalog differs

PLAN 4.7 copies the catalogs verbatim; PLAN 1 (Naming, decision 2) says only user-visible branding becomes Fortknox
and wire identifiers keep their names. The file is copied as text, never parsed and re-serialised, so formatting,
key order and Accounted's duplicate keys survive byte for byte. Only JSON string *values* are rewritten (keys such as
`tab_accounted` or `source_accounted` are lookup identifiers and stay):

  accounted.se           -> fortknox.example   (the placeholder domain, DECISIONS tenancy.api.02)
  GNUBOK_CONNECTOR_KEY   -> FORTKNOX_CONNECTOR_KEY (env prefix, DECISIONS tenancy.api.04)
  /accounted:<command>   -> /fortknox:<command> (the Claude plugin is published as `fortknox`, FOLLOWUPS)
  Accounteds / accounteds (sv genitive) -> Fortknox / fortknox
  Accounted              -> Fortknox            (not `Accounted://` resource URIs, as in record_platform_errors.py)
  accounted (the product, lowercase) -> fortknox, except the English verb "accounted for"

Kept as wire identifiers: the MCP tool aliases `accounted_*` (accounted_get_task, ...) and the API key prefix
`gnubok_sk_`. After rewriting, the script checks that the key tree is unchanged and that every remaining
"accounted"/"gnubok" in a value is one of those identifiers.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

ACCOUNTED_SRC = Path("/home/simon/.cache/fortknox/accounted-src")
REPO = Path(__file__).resolve().parents[3]
TARGET_DIR = REPO / "apps/web/src/messages"

RULES: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"\baccounted\.se\b"), "fortknox.example"),
    (re.compile(r"\bGNUBOK_CONNECTOR_KEY\b"), "FORTKNOX_CONNECTOR_KEY"),
    (re.compile(r"/accounted:(?=[a-z])"), "/fortknox:"),
    (re.compile(r"\bAccounteds\b"), "Fortknox"),
    (re.compile(r"\baccounteds\b"), "fortknox"),
    (re.compile(r"\bAccounted\b(?!://)"), "Fortknox"),
    (re.compile(r"\baccounted\b(?![_:]| for\b)"), "fortknox"),
]

# What may still say accounted/gnubok after the rules ran: wire identifiers and the English verb.
ALLOWED_LEFT = re.compile(r"\baccounted_[a-z_]+|\bgnubok_sk_|\baccounted for\b|Accounted://")
LEFTOVER = re.compile(r"(?i)accounted|gnubok")

# A JSON string token; group 1 is its body.
STRING = re.compile(r'"((?:[^"\\]|\\.)*)"')


def rebrand_value(body: str) -> str:
    for pattern, replacement in RULES:
        body = pattern.sub(replacement, body)
    return body


def rebrand(text: str) -> str:
    out: list[str] = []
    pos = 0
    for match in STRING.finditer(text):
        out.append(text[pos : match.start()])
        rest = text[match.end() :]
        is_key = rest.lstrip(" \t\r\n").startswith(":")
        out.append(match.group(0) if is_key else f'"{rebrand_value(match.group(1))}"')
        pos = match.end()
    out.append(text[pos:])
    return "".join(out)


def key_tree(node: object) -> object:
    if isinstance(node, dict):
        return {k: key_tree(v) for k, v in node.items()}
    if isinstance(node, list):
        return [key_tree(v) for v in node]
    return type(node).__name__


def leaves(node: object, prefix: str = ""):
    if isinstance(node, dict):
        for k, v in node.items():
            yield from leaves(v, f"{prefix}.{k}" if prefix else k)
    elif isinstance(node, list):
        for i, v in enumerate(node):
            yield from leaves(v, f"{prefix}[{i}]")
    elif isinstance(node, str):
        yield prefix, node


def verify(source: str, ported: str) -> list[str]:
    problems: list[str] = []
    src, dst = json.loads(source), json.loads(ported)
    if key_tree(src) != key_tree(dst):
        problems.append("the key tree differs from Accounted's catalog")
    for path, value in leaves(dst):
        if LEFTOVER.search(ALLOWED_LEFT.sub("", value)):
            problems.append(f"unbranded value at {path}: {value[:120]!r}")
    return problems


def main(argv: list[str]) -> int:
    if not argv or argv[0] not in ("en", "sv"):
        print(__doc__)
        return 2
    locale, check = argv[0], "--check" in argv[1:]
    source = (ACCOUNTED_SRC / f"src/messages/{locale}.json").read_text(encoding="utf-8")
    ported = rebrand(source)
    problems = verify(source, ported)
    if problems:
        print("\n".join(problems), file=sys.stderr)
        return 1
    target = TARGET_DIR / f"{locale}.json"
    if check:
        if not target.exists() or target.read_text(encoding="utf-8") != ported:
            print(f"{target.relative_to(REPO)} is not what port_messages.py {locale} generates", file=sys.stderr)
            return 1
        return 0
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(ported, encoding="utf-8")
    changed = sum(a != b for a, b in zip(source.splitlines(), ported.splitlines(), strict=True))
    print(f"wrote {target.relative_to(REPO)} ({changed} lines rebranded)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
