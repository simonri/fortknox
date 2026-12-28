"""The behandlingshistorik's shapes and categories (port of src/lib/reports/behandlingshistorik-types.ts)."""

from typing import Literal, NotRequired, TypedDict, get_args

type BehandlingshistorikCategory = Literal["verifikation", "kontoplan", "installningar", "period", "import", "atkomst", "arkiv", "beslut", "ovrigt"]
BEHANDLINGSHISTORIK_CATEGORIES: tuple[BehandlingshistorikCategory, ...] = get_args(BehandlingshistorikCategory.__value__)

type BehandlingshistorikActorType = Literal["user", "api_key", "mcp_oauth", "cron", "agent_chat", "system", "service_account"]

type BehandlingshistorikSource = Literal[
  "journal_entries", "audit_log", "rattelse_log", "migration_reset", "sie_import", "bank_file_import", "collection_case", "suggestion_log"
]


class BehandlingshistorikActor(TypedDict):
  type: BehandlingshistorikActorType
  user_id: str | None
  label: str
  """Human-readable: e-mail for users, key name for API keys, "Systemet", ..."""


class BehandlingshistorikVerifiedPrincipal(TypedDict):
  """The principal the database itself observed when a verifikat was posted (journal_entries.committed_auth_role /
  committed_auth_uid), as opposed to the actor, which the application asserts."""

  role: str
  """Database role of the committing request: authenticated, service_role, or a login role such as postgres."""
  user_id: str | None
  label: str
  """Human-readable, Swedish like the actor label: "Inloggad användare: anna@...", "Applikationsservern (service_role)"."""


class BehandlingshistorikEvent(TypedDict):
  id: str
  """Stable per source row, e.g. `audit:<uuid>`, `entry:<uuid>`."""
  occurred_at: str
  """Registreringstidpunkt, ISO 8601 UTC."""
  category: BehandlingshistorikCategory
  code: str
  """Stable machine code, e.g. `journal_entry.committed`."""
  event: str
  """Swedish event label (räkenskapsinformation: stays Swedish in both locales)."""
  object: str | None
  """What the event concerns: voucher label, account, period name, file name."""
  actor: BehandlingshistorikActor
  verified: NotRequired[BehandlingshistorikVerifiedPrincipal]
  """Only on a posted verifikat that carries the database's own stamp: absent on every other event and on verifikat posted before
  the stamp existed."""
  details: list[str]
  """Human-readable detail lines (field diffs, counts, reasons)."""
  source: BehandlingshistorikSource
  count: int
  """Number of underlying rows this event summarises (burst collapse)."""


class BehandlingshistorikCompany(TypedDict):
  name: str
  org_number: str | None


class BehandlingshistorikPeriod(TypedDict):
  id: str
  name: str
  start: str
  end: str


BehandlingshistorikRange = TypedDict("BehandlingshistorikRange", {"from": str, "to": str})


class BehandlingshistorikReport(TypedDict):
  company: BehandlingshistorikCompany
  period: BehandlingshistorikPeriod
  range: BehandlingshistorikRange
  """Effective window (ISO dates, inclusive)."""
  mode: Literal["fiscal_year", "date_range"]
  generated_at: str
  app_version: str | None
  """Running software version at generation time (BFNAR 2013:2 p. 9.16 second paragraph)."""
  total_events: int
  by_category: dict[BehandlingshistorikCategory, int]
  events: list[BehandlingshistorikEvent]
  category_filter: NotRequired[list[BehandlingshistorikCategory] | None]
  """Category filter the report was generated with, if any (shown as "Kategori" on the document)."""


BEHANDLINGSHISTORIK_CATEGORY_LABELS: dict[BehandlingshistorikCategory, str] = {
  "verifikation": "Verifikationer",
  "kontoplan": "Kontoplan",
  "installningar": "Inställningar",
  "period": "Räkenskapsår",
  "import": "Import",
  "atkomst": "Åtkomst",
  "arkiv": "Arkiv",
  "beslut": "Beslut och förslag",
  "ovrigt": "Övrigt",
}
"""Swedish category labels for exports and the statutory document."""
