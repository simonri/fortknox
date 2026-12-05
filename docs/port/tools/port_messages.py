#!/usr/bin/env python3
"""Copy Accounted's message catalogs into apps/web/src/messages with Fortknox branding (web_shell.web.04/.05).

  python3 docs/port/tools/port_messages.py en          # writes apps/web/src/messages/en.json
  python3 docs/port/tools/port_messages.py sv --check  # exits 1 if the committed catalog differs
  python3 docs/port/tools/port_messages.py en --no-carry  # head only, once every module delta chunk has closed

PLAN 4.7 copies the catalogs verbatim; PLAN 1 (Naming, decision 2) says only user-visible branding becomes Fortknox
and wire identifiers keep their names. With --no-carry the file is copied as text, never parsed and re-serialised, so
formatting, key order and Accounted's duplicate keys survive byte for byte (see Carry below for the default). Only JSON string *values* are rewritten (keys such as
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

Carry (web_shell.delta.04, DECISIONS): after a re-pin, components still ported at the base pin read keys the head
catalog dropped (1360 of them at b0b481b9d..f55bc8614). Until their module delta chunks bring them to head, the
catalog is the head catalog plus every base-only leaf, appended at the end of its parent object, so those components
keep rendering their text instead of key paths. Carrying needs a parse and a re-serialisation (2-space indent, as
Accounted's files): Accounted's duplicate keys collapse as JSON.parse does (last value wins, first position). Once the
last delta chunk closes, regenerate with --no-carry (FOLLOWUPS web_shell.delta.04); message-keys.test.ts then shows
any key a component still reads that the head dropped.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

from pin import base_tree, head_tree

ACCOUNTED_SRC = head_tree()
ACCOUNTED_BASE = base_tree()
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


def carry(head: dict, base: dict) -> int:
    """Add to `head` every leaf of `base` it lacks; returns how many leaves were added."""
    added = 0
    for key, value in base.items():
        if key not in head:
            head[key] = value
            added += sum(1 for _ in leaves(value)) or 1
        elif isinstance(value, dict) and isinstance(head[key], dict):
            added += carry(head[key], value)
    return added


def expected_tree(source: str, base: str | None) -> object:
    tree = json.loads(source)
    if base is not None:
        carry(tree, json.loads(base))
    return key_tree(tree)


def verify(source: str, ported: str, base: str | None) -> list[str]:
    problems: list[str] = []
    dst = json.loads(ported)
    if expected_tree(source, base) != key_tree(dst):
        problems.append("the key tree differs from Accounted's catalog (plus the carried base keys)")
    for path, value in leaves(dst):
        if LEFTOVER.search(ALLOWED_LEFT.sub("", value)):
            problems.append(f"unbranded value at {path}: {value[:120]!r}")
    return problems


def main(argv: list[str]) -> int:
    if not argv or argv[0] not in ("en", "sv"):
        print(__doc__)
        return 2
    locale, check, no_carry = argv[0], "--check" in argv[1:], "--no-carry" in argv[1:]
    source = (ACCOUNTED_SRC / f"src/messages/{locale}.json").read_text(encoding="utf-8")
    base = None if no_carry else (ACCOUNTED_BASE / f"src/messages/{locale}.json").read_text(encoding="utf-8")
    ported = rebrand(source)
    carried = 0
    if base is not None:
        tree = json.loads(ported)
        carried = carry(tree, json.loads(rebrand(base)))
        if carried:
            ported = json.dumps(tree, ensure_ascii=False, indent=2) + "\n"
    problems = verify(source, ported, base)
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
    print(f"wrote {target.relative_to(REPO)} ({carried} base-only leaves carried)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
