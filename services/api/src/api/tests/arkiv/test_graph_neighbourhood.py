"""Port of src/lib/arkiv/graph/__tests__/neighbourhood.test.ts."""

from api.arkiv.graph.neighbourhood import NODE_CAP, neighbourhood_of
from api.arkiv.graph.types import ClusterId, CompanyGraph, GraphLink, GraphNode, LinkKind, NodeKind


def node(ref: str, cluster: ClusterId, kind: NodeKind, label: str) -> GraphNode:
  return {"ref": ref, "cluster": cluster, "kind": kind, "label": label, "weight": 2, "meta": {}}


def link(source: str, target: str, link_kind: LinkKind, **evidence: str | int) -> GraphLink:
  return {"source": source, "target": target, "kind": link_kind, "evidence": dict(evidence)}


def graph_of(nodes: list[GraphNode], links: list[GraphLink]) -> CompanyGraph:
  return {
    "company": {"ref": "company:c", "name": "X"},
    "version": 2,
    "computed_at": "2026-10-01T00:00:00Z",
    "period": {"from": "2025-10-01", "to": "2026-10-01"},
    "months": [],
    "series": {},
    "clusters": [],
    "nodes": nodes,
    "links": links,
    "truncated": False,
  }


GRAPH = graph_of(
  [
    node("agreement:a", "agreement", "agreement", "Låneavtal Almi"),
    node("party:p", "party", "party", "Almi"),
    node("account:2350", "ledger", "account", "2350 Banklån"),
    node("document:d", "document", "document", "Skuldebrev.pdf"),
    node("authority:skatteverket", "authority", "authority", "Skatteverket"),
    node("account:2610", "ledger", "account", "2610 Moms"),
  ],
  [
    link("agreement:a", "party:p", "party", kind="fk"),
    link("agreement:a", "account:2350", "matched", kind="match", amount=31251, payments=3),
    link("agreement:a", "document:d", "source", kind="fk"),
    link("authority:skatteverket", "account:2610", "posting", kind="derived"),
  ],
)
AROUND_THE_LOAN = ["account:2350", "agreement:a", "document:d", "party:p"]


class TestNeighbourhoodOf:
  def test_walks_the_hops_around_one_record_and_writes_the_adjacency_in_plain_words(self) -> None:
    one = neighbourhood_of(GRAPH, "agreement:a", 1)
    assert one is not None
    assert sorted(n["ref"] for n in one["nodes"]) == AROUND_THE_LOAN
    assert len(one["links"]) == 3
    lines = one["text"].split("\n")
    assert lines[0] == "Låneavtal Almi (agreement:a), agreement"
    assert "Låneavtal Almi (agreement:a) was paid through 2350 Banklån (account:2350) [31 251 kr, 3 payments, match]" in lines
    assert one["capped"] is False

  def test_reaches_further_with_depth_and_answers_none_for_a_ref_that_is_not_in_the_graph(self) -> None:
    two, one = neighbourhood_of(GRAPH, "party:p", 2), neighbourhood_of(GRAPH, "party:p", 1)
    assert two is not None and one is not None
    assert sorted(n["ref"] for n in two["nodes"]) == AROUND_THE_LOAN
    assert len(one["nodes"]) == 2
    assert neighbourhood_of(GRAPH, "party:nope", 1) is None

  def test_stops_at_the_node_cap_and_says_so(self) -> None:
    accounts = [node(f"account:{n}", "ledger", "account", str(n)) for n in range(1000, 1000 + NODE_CAP)]
    wide = graph_of([node("party:p", "party", "party", "Almi"), *accounts], [link("party:p", a["ref"], "posting", kind="fk") for a in accounts])
    found = neighbourhood_of(wide, "party:p", 1)
    assert found is not None
    assert (len(found["nodes"]), found["capped"]) == (NODE_CAP, True)
