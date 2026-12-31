"""The graph read model (port of src/lib/arkiv/graph/types.ts): one picture of everything Fortknox knows about a company, for the
page and for agents alike.

The one rule: the graph is never a second truth. Every node is a row that exists, every link is a foreign key, a match the
pipeline made, or an aggregate of those. A node's `ref` is the record reference the MCP tools already take (agreement:<id>,
party:<id>, document:<id>, fact:<id>), plus the ledger and derived kinds this model adds. The graph is stored and served as
JSON, so its shapes are dicts."""

from decimal import Decimal
from typing import Any, Literal, TypedDict

type ClusterId = Literal["ledger", "party", "agreement", "document", "fact", "person", "authority", "upcoming"]

type NodeKind = Literal[
  "account",
  "party",
  # A counterparty known only from the bank text so far: no party row yet (the resolver is opt-in).
  "merchant",
  "parties_folded",
  "agreement",
  "expected",
  "document",
  "documents_folded",
  "fact",
  "person",
  "authority",
  "obligation",
  "deadline",
]

type LinkKind = Literal["posting", "source", "party", "matched", "upcoming", "authority", "link", "role", "expected"]


class GraphNode(TypedDict):
  ref: str
  cluster: ClusterId
  kind: NodeKind
  label: str
  weight: Decimal | float
  """Relative size for a renderer: money moved, balance, or a count. Never a currency amount by itself."""
  meta: dict[str, Any]
  """Small, typed facts about the node: amount, ends_on, doc_type, count, since."""


class GraphLink(TypedDict):
  source: str
  target: str
  kind: LinkKind
  evidence: dict[str, Any]
  """Why this link exists: a foreign key, a match, or an aggregate with counts and amounts."""


class GraphCompany(TypedDict):
  ref: str
  name: str


GraphPeriod = TypedDict("GraphPeriod", {"from": str, "to": str})


class GraphCluster(TypedDict):
  id: ClusterId
  label: str
  count: int


class CompanyGraph(TypedDict):
  company: GraphCompany
  version: int
  """Which builder drew it; a snapshot from an older builder is rebuilt on the next read, so a deploy never serves
  yesterday's rules."""
  computed_at: str
  period: GraphPeriod
  """The twelve months the ledger side covers."""
  months: list[str]
  """Month keys (YYYY-MM) and per-account movement, so time is a filter over the same snapshot."""
  series: dict[str, list[Any]]
  clusters: list[GraphCluster]
  nodes: list[GraphNode]
  links: list[GraphLink]
  truncated: bool
  """True when a source table was cut at its read limit; the picture is then a sample, and says so."""


CLUSTER_LABELS: dict[ClusterId, str] = {
  "ledger": "Bokföring",
  "party": "Motparter",
  "agreement": "Avtal",
  "document": "Dokument",
  "fact": "Företagsfakta",
  "person": "Personer",
  "authority": "Myndigheter",
  "upcoming": "Kommande",
}
