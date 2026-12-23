"""Static scan for the writers of links (api.bookkeeping.link_basis), the port of
src/lib/links/__tests__/link-writer-scan.ts. Reads the code, never a database.

Accounted's writers were Supabase query-builder chains; Fortknox's are SQL text in Python. A site is a statement that
writes a link:
  - transaction_voucher_links, invoice_payments, supplier_invoice_payments, account_reconciliation_settlements: every
    INSERT, and every UPDATE that sets journal_entry_id or transaction_id;
  - transactions, document_attachments: a write that sets journal_entry_id to anything but a literal NULL (the verifikat
    link those rows carry);
plus every upload_document() call whose metadata names a journal_entry_id.

An UPDATE whose SET list is interpolated is read through the names it interpolates, as assigned in its function. When
they come from the function's parameters, its callers in the same file are the sites, each read by the argument it hands
over. A writer is stamped when its statement (or what it interpolates or hands over) names link_basis, or, for
upload_document, linkBasis.

SQL writers are the functions the database still holds (sql_body_writes_link over pg_proc): most of Accounted's moved to
Python, where the scan above reads them.
"""

import ast
import re
from collections import Counter
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

LINK_ROW_TABLES = ("transaction_voucher_links", "invoice_payments", "supplier_invoice_payments", "account_reconciliation_settlements")
LINK_COLUMN_TABLES = ("transactions", "document_attachments")
_TABLES = "|".join((*LINK_ROW_TABLES, *LINK_COLUMN_TABLES))

_INSERT = re.compile(rf"INSERT\s+INTO\s+(?:public\.)?({_TABLES})\b\s*(?:\(([^)]*)\))?", re.I)
_UPDATE = re.compile(rf"UPDATE\s+(?:public\.)?({_TABLES})\b(?:\s+(?:AS\s+)?(?!SET\b)[a-z_]+)?\s+SET\s+([\s\S]*?)(?:\bWHERE\b|\bFROM\b|\bRETURNING\b|;|$)", re.I)
# UPDATE {table} SET ...: the table a loop of the function names.
_TABLE_LOOP_UPDATE = re.compile(r"UPDATE\s+\{([a-z_]+)\}\s+SET\s+([\s\S]*?)(?:\bWHERE\b|$)", re.I)
_PLACEHOLDER = re.compile(r"\{([^{}]*)\}")


@dataclass(frozen=True, slots=True)
class LinkWriterSite:
  # Relative to api/.
  file: str
  line: int
  table: str
  op: str
  stamped: bool


type _Function = ast.FunctionDef | ast.AsyncFunctionDef


def source_files(root: Path = ROOT) -> list[Path]:
  return sorted(f for f in root.rglob("*.py") if "tests" not in f.relative_to(root).parts)


def _sql_text(node: ast.AST) -> str | None:
  """The text of a string expression, each interpolation as {source}; None when it is not one."""
  if isinstance(node, ast.Constant):
    return node.value if isinstance(node.value, str) else None
  if isinstance(node, ast.JoinedStr):
    return "".join(
      str(v.value) if isinstance(v, ast.Constant) else "{" + ast.unparse(v.value) + "}" for v in node.values if isinstance(v, ast.Constant | ast.FormattedValue)
    )
  if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
    left, right = _sql_text(node.left), _sql_text(node.right)
    if left is None and right is None:
      return None
    return (left if left is not None else "{" + ast.unparse(node.left) + "}") + (right if right is not None else "{" + ast.unparse(node.right) + "}")
  return None


def _walk(node: ast.AST, functions: tuple[_Function, ...] = ()) -> Iterator[tuple[ast.AST, tuple[_Function, ...]]]:
  """Every node with the functions around it. A string expression is one node; a docstring is none."""
  yield node, functions
  if _sql_text(node) is not None:
    return
  inside = (*functions, node) if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) else functions
  for child in ast.iter_child_nodes(node):
    if isinstance(child, ast.Expr) and isinstance(child.value, ast.Constant):
      continue
    yield from _walk(child, inside)


def _names(source: str) -> set[str]:
  return {n.id for n in ast.walk(ast.parse(source, mode="eval")) if isinstance(n, ast.Name)}


def _assigned(function: _Function, names: set[str]) -> str:
  """The source of what `function` assigns to `names`, and to the names those read, whole statements."""
  seen: set[str] = set()
  found: list[str] = []
  pending = set(names)
  while pending:
    name = pending.pop()
    seen.add(name)
    for node in ast.walk(function):
      if isinstance(node, ast.Assign | ast.AnnAssign | ast.AugAssign):
        targets = node.targets if isinstance(node, ast.Assign) else [node.target]
        roots = {t.value.id if isinstance(t, ast.Subscript) and isinstance(t.value, ast.Name) else t.id if isinstance(t, ast.Name) else None for t in targets}
        if name in roots:
          found.append(ast.unparse(node))
          if node.value is not None:
            pending |= {n.id for n in ast.walk(node.value) if isinstance(n, ast.Name)} - seen
  return "\n".join(found)


def _sets_column(text: str, column: str) -> bool:
  """Does the SQL or Python text set `column` to anything but a literal NULL / None?"""
  for m in re.finditer(rf"\b{column}\s*=\s*([^\s,]+)", text):
    if not re.match(r"(NULL|None)\b", m[1], re.I):
      return True
  return any(not re.match(r"None\b", m[1]) for m in re.finditer(rf"""['"]{column}['"]\]?\s*[:=]\s*(\S+)""", text))


def _writes_link(table: str, text: str) -> bool:
  return _sets_column(text, "journal_entry_id") or (table in LINK_ROW_TABLES and _sets_column(text, "transaction_id"))


def _interpolated(text: str) -> set[str]:
  return {name for source in _PLACEHOLDER.findall(text) for name in _names(source)}


@dataclass(frozen=True, slots=True)
class _Relay:
  """A function that writes the columns its caller hands over in `columns` (its parameters, in order)."""

  table: str
  op: str
  parameters: tuple[str, ...]
  columns: frozenset[str]

  def arguments(self, call: ast.Call) -> list[ast.expr]:
    positional = [a for name, a in zip(self.parameters, call.args, strict=False) if name in self.columns]
    return [*positional, *(k.value for k in call.keywords if k.arg in self.columns)]


def _relay(function: _Function, table: str, op: str, interpolated: set[str]) -> _Relay:
  a = function.args
  parameters = tuple(p.arg for p in (*a.posonlyargs, *a.args, *a.kwonlyargs))
  read = interpolated | set(re.findall(r"[A-Za-z_]\w*", _assigned(function, interpolated)))
  return _Relay(table, op, parameters, frozenset(read & set(parameters)))


def _loop_tables(function: _Function, name: str) -> list[str]:
  """The link tables a `for name in (...)` of the function runs over."""
  loops = [n.iter for n in ast.walk(function) if isinstance(n, ast.For) and any(isinstance(t, ast.Name) and t.id == name for t in ast.walk(n.target))]
  link_tables = {str(c.value) for loop in loops for c in ast.walk(loop) if isinstance(c, ast.Constant)} & {*LINK_ROW_TABLES, *LINK_COLUMN_TABLES}
  return sorted(link_tables)


def _callee(call: ast.Call) -> str | None:
  if isinstance(call.func, ast.Name):
    return call.func.id
  return call.func.attr if isinstance(call.func, ast.Attribute) else None


def _scan_file(file: str, tree: ast.Module) -> list[LinkWriterSite]:
  sites: list[LinkWriterSite] = []
  # Functions that write the columns their caller hands over, by name.
  relays: dict[str, _Relay] = {}
  nodes = list(_walk(tree))
  for node, functions in nodes:
    sql = _sql_text(node)
    if sql is None:
      continue
    line = node.lineno  # type: ignore[attr-defined]
    for m in _INSERT.finditer(sql):
      table = m[1].lower()
      if table in LINK_ROW_TABLES or re.search(r"\bjournal_entry_id\b", m[2] or ""):
        sites.append(LinkWriterSite(file, line, table, "insert", "link_basis" in sql))
      elif functions and "{" in (m[2] or ""):
        relays[functions[-1].name] = _relay(functions[-1], table, "insert", _interpolated(m[2]))
    for m in _UPDATE.finditer(sql):
      table, assigned = m[1].lower(), m[2]
      interpolated = _interpolated(assigned)
      resolved = "\n".join([assigned, *(_assigned(f, interpolated) for f in functions[-1:])])
      if _writes_link(table, resolved):
        sites.append(LinkWriterSite(file, line, table, "update", "link_basis" in resolved))
      elif functions and interpolated:
        relays[functions[-1].name] = _relay(functions[-1], table, "update", interpolated)
    for m in _TABLE_LOOP_UPDATE.finditer(sql):
      for table in _loop_tables(functions[-1], m[1]) if functions else []:
        if _writes_link(table, m[2]):
          sites.append(LinkWriterSite(file, line, table, "update", "link_basis" in m[2]))

  for node, functions in nodes:
    if not isinstance(node, ast.Call):
      continue
    name = _callee(node)
    if name in relays:
      relay = relays[name]
      payload = _handed_over(relay.arguments(node), functions)
      if _writes_link(relay.table, payload):
        sites.append(LinkWriterSite(file, node.lineno, relay.table, relay.op, "link_basis" in payload))
    elif name == "upload_document" and len(node.args) >= 5:
      payload = _handed_over([node.args[4]], functions)
      if _sets_column(payload, "journal_entry_id"):
        sites.append(LinkWriterSite(file, node.lineno, "document_attachments", "upload_document", "linkBasis" in payload))
  return sites


def _handed_over(arguments: Sequence[ast.expr], functions: Sequence[_Function]) -> str:
  names = {n.id for a in arguments for n in ast.walk(a) if isinstance(n, ast.Name)}
  return "\n".join([*(ast.unparse(a) for a in arguments), *(_assigned(f, names) for f in functions[-1:])])


def scan_application_writers(root: Path = ROOT) -> list[LinkWriterSite]:
  sites: list[LinkWriterSite] = []
  for path in source_files(root):
    source = path.read_text()
    if re.search(rf"\b({_TABLES})\b|upload_document\(", source):
      sites += _scan_file(str(path.relative_to(root)), ast.parse(source))
  return sites


def scan_source(source: str) -> list[LinkWriterSite]:
  return _scan_file("<source>", ast.parse(source))


def unstamped_by_file(sites: Sequence[LinkWriterSite]) -> dict[str, int]:
  return dict(Counter(s.file for s in sites if not s.stamped))


def sql_body_writes_link(body: str) -> bool:
  """Does a SQL function's body write a link?"""
  body = re.sub(r"--[^\n]*", "", body)
  for m in _INSERT.finditer(body):
    if m[1].lower() in LINK_ROW_TABLES or re.search(r"\bjournal_entry_id\b", m[2] or "", re.I):
      return True
  return any(_sets_column(m[2], "journal_entry_id") for m in _UPDATE.finditer(body))
