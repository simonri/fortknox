"""The subgraph around one record (port of src/lib/arkiv/graph/neighbourhood.ts): every node within `depth` hops, with the links
between them, plus a plain-text adjacency list. The JSON is what a page draws; the text is what a model reads best."""

from collections import deque
from collections.abc import Mapping
from typing import Any, TypedDict

from api.arkiv.graph.types import CompanyGraph, GraphLink, GraphNode, LinkKind
from api.arkiv.numbers import whole
from api.common.js_error import is_number, js_str

NODE_CAP = 150


class Neighbourhood(TypedDict):
  center: str
  depth: int
  nodes: list[GraphNode]
  links: list[GraphLink]
  capped: bool
  """True when the walk stopped at the node cap; the picture is then partial and says so."""
  text: str


def neighbourhood_of(graph: CompanyGraph, ref: str, depth: int) -> Neighbourhood | None:
  by_ref = {n["ref"]: n for n in graph["nodes"]}
  if ref not in by_ref:
    return None
  adjacency: dict[str, list[GraphLink]] = {}
  for link in graph["links"]:
    adjacency.setdefault(link["source"], []).append(link)
    adjacency.setdefault(link["target"], []).append(link)
  seen = {ref: 0}
  queue = deque([ref])
  capped = False
  while queue:
    current = queue.popleft()
    distance = seen[current]
    if distance >= depth:
      continue
    for link in adjacency.get(current, []):
      other = link["target"] if link["source"] == current else link["source"]
      if other in seen:
        continue
      if len(seen) >= NODE_CAP:
        capped = True
        break
      seen[other] = distance + 1
      queue.append(other)
  nodes = [by_ref[r] for r in seen if r in by_ref]
  links = [link for link in graph["links"] if link["source"] in seen and link["target"] in seen]
  return {"center": ref, "depth": depth, "nodes": nodes, "links": links, "capped": capped, "text": _render(by_ref[ref], nodes, links, seen)}


_VERB: dict[LinkKind, str] = {
  "posting": "books against",
  "source": "has its source in",
  "party": "is with",
  "matched": "was paid through",
  "upcoming": "produces",
  "authority": "is behind",
  "link": "is linked to",
  "role": "is paid through",
  "expected": "is missing, judged from",
}


def _evidence_text(evidence: Mapping[str, Any]) -> str:
  parts = [f"{whole(evidence['amount'])} kr"] if is_number(evidence.get("amount")) else []
  parts += [f"{js_str(evidence[name])} {name}" for name in ("payments", "entries", "documents") if is_number(evidence.get(name))]
  if isinstance(evidence.get("kind"), str):
    parts.append(evidence["kind"])
  return f" [{', '.join(parts)}]" if parts else ""


def _render(center: GraphNode, nodes: list[GraphNode], links: list[GraphLink], distance: Mapping[str, int]) -> str:
  label = {n["ref"]: n["label"] for n in nodes}
  lines = [f"{center['label']} ({center['ref']}), {center['cluster']}"]
  for link in sorted(links, key=lambda link: min(distance[link["source"]], distance[link["target"]])):
    source, target = link["source"], link["target"]
    lines.append(f"{label[source]} ({source}) {_VERB[link['kind']]} {label[target]} ({target}){_evidence_text(link['evidence'])}")
  return "\n".join(lines)
