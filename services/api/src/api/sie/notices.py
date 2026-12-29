"""Import notices (port of src/lib/import/notices.ts): one severity model for everything an import tells the user that is
not a hard error. A notice carries a code (an i18n key under `import_notices.*`), a severity and params:

- `action`: a money or legal consequence, or something the user must do;
- `notice`: worth knowing, no money consequence (rows skipped for a bad date);
- `info`: it happened, nothing to do (accounts created, duplicates skipped).

The older `warnings: list[str]` stays filled in everywhere, for API, MCP and import_documentation readers.
"""

from collections.abc import Collection, Iterable, Mapping
from typing import Any, Literal, NotRequired, TypedDict

type ImportNoticeSeverity = Literal["info", "notice", "action"]


class ImportNotice(TypedDict):
  code: str
  severity: ImportNoticeSeverity
  params: NotRequired[dict[str, str | int | float]]


class ImportNoticeGroups(TypedDict):
  actions: list[ImportNotice]
  notices: list[ImportNotice]
  infos: list[ImportNotice]


_SEVERITY_ORDER: dict[ImportNoticeSeverity, int] = {"action": 0, "notice": 1, "info": 2}


def make_notice(code: str, severity: ImportNoticeSeverity, params: dict[str, str | int | float] | None = None) -> ImportNotice:
  notice: ImportNotice = {"code": code, "severity": severity}
  if params is not None:
    notice["params"] = params
  return notice


def group_notices(notices: Iterable[ImportNotice]) -> ImportNoticeGroups:
  """groupNotices: split by severity, in the order they came within each."""
  groups: ImportNoticeGroups = {"actions": [], "notices": [], "infos": []}
  for notice in notices:
    if notice["severity"] == "action":
      groups["actions"].append(notice)
    elif notice["severity"] == "notice":
      groups["notices"].append(notice)
    else:
      groups["infos"].append(notice)
  return groups


def sort_notices(notices: Iterable[ImportNotice]) -> list[ImportNotice]:
  """sortNotices: actions first, then notices, then info."""
  return sorted(notices, key=lambda n: _SEVERITY_ORDER[n["severity"]])


def legacy_notices(warnings: Iterable[str] | None, severity: ImportNoticeSeverity = "notice") -> list[ImportNotice]:
  """legacyNotices: free-text warnings that have no structured twin, shown as they are."""
  return [make_notice("legacy", severity, {"text": text}) for text in warnings or ()]


def notices_from_parse_issues(issues: Iterable[Mapping[str, Any]] | None) -> list[ImportNotice]:
  """noticesFromParseIssues: a parser's issues as notices. Errors are left out: they stop the import and are shown as
  errors."""
  out: list[ImportNotice] = []
  for issue in issues or ():
    if issue["severity"] == "error":
      continue
    row = issue["row"] if issue.get("row") is not None else issue["line"] if issue.get("line") is not None else 0
    severity: ImportNoticeSeverity = "notice" if issue["severity"] == "warning" else "info"
    if row > 0:
      out.append(make_notice("parse_issue_row", severity, {"row": row, "message": issue["message"]}))
    else:
      out.append(make_notice("parse_issue", severity, {"message": issue["message"]}))
  return out


def resolve_notices(source: Mapping[str, Any], exclude: Collection[str] = ()) -> list[ImportNotice]:
  """resolveNotices: the structured list where the producer carries one (an empty list is an answer), else the older
  strings wrapped. `exclude` drops codes whose fact the page already shows."""
  found = source.get("notices")
  notices = found if isinstance(found, list) else legacy_notices(source.get("warnings"))
  return sort_notices(n for n in notices if n["code"] not in exclude)
