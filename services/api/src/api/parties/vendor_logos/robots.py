"""robots.txt, as far as the logo fetcher needs it: whether our user agent may fetch a path (port of
src/lib/vendor-logos/robots.ts). Pure.

The group for our own product token (FortknoxLogoFetcher) applies when there is one, else the `*` group. Within it the
longest matching Allow or Disallow wins, Allow on a tie; `*` matches any run of characters and a trailing `$` anchors the
end (RFC 9309). An empty Disallow allows all.
"""

import re
from dataclasses import dataclass, field

from api.common.zod import js_trim

ROBOTS_PRODUCT_TOKEN = "fortknoxlogofetcher"

_LINE_END = re.compile(r"\r?\n|\r")


@dataclass(frozen=True, slots=True)
class Rule:
  allow: bool
  pattern: str


@dataclass(frozen=True, slots=True)
class RobotsRules:
  rules: tuple[Rule, ...] = ()


# Rules that allow everything: no robots.txt, or one we may ignore (4xx).
ALLOW_ALL = RobotsRules()


@dataclass(slots=True)
class _Group:
  agents: list[str] = field(default_factory=list)
  rules: list[Rule] = field(default_factory=list)


def parse_robots(text: str, product_token: str = ROBOTS_PRODUCT_TOKEN) -> RobotsRules:
  groups: list[_Group] = []
  last_was_agent = False
  for raw_line in _LINE_END.split(text):
    # A comment runs to the end of the line, and RFC 9309 ends a line only at CR or LF.
    name, colon, rest = js_trim(raw_line.partition("#")[0]).partition(":")
    if not colon:
      continue
    directive, value = js_trim(name).lower(), js_trim(rest)
    if directive == "user-agent":
      if not groups or not last_was_agent:
        groups.append(_Group())
      groups[-1].agents.append(value.lower())
      last_was_agent = True
      continue
    last_was_agent = False
    if groups and (directive == "allow" or (directive == "disallow" and value)):
      groups[-1].rules.append(Rule(allow=directive == "allow", pattern=value))
  token = product_token.lower()
  # The version after the / runs to the end of the value, as a comment does.
  own = [g for g in groups if any(js_trim(agent.partition("/")[0]) == token for agent in g.agents)]
  chosen = own or [g for g in groups if "*" in g.agents]
  return RobotsRules(tuple(rule for g in chosen for rule in g.rules))


def pattern_matches(pattern: str, path: str) -> bool:
  """Whether a robots pattern matches a path from its start: `*` is any run of characters, a trailing `$` anchors the
  end. Iterative wildcard matching (one backtrack point), so a hostile pattern costs at most pattern x path steps, never
  an exponential regular expression."""
  anchored = pattern.endswith("$")
  p = pattern[:-1] if anchored else pattern
  pi = si = mark = 0
  star = -1
  while si < len(path):
    if pi < len(p) and p[pi] != "*" and p[pi] == path[si]:
      pi += 1
      si += 1
    elif pi < len(p) and p[pi] == "*":
      star = pi
      pi += 1
      mark = si
    elif pi >= len(p) and not anchored:
      return True
    elif star >= 0:
      pi = star + 1
      mark += 1
      si = mark
    else:
      return False
  while pi < len(p) and p[pi] == "*":
    pi += 1
  return pi == len(p)


def robots_allows(rules: RobotsRules, path_with_query: str) -> bool:
  """Whether the path (with its query) may be fetched under these rules."""
  best: Rule | None = None
  for rule in rules.rules:
    if not rule.pattern.startswith(("/", "*")) or not pattern_matches(rule.pattern, path_with_query):
      continue
    if best is None or len(rule.pattern) > len(best.pattern) or (len(rule.pattern) == len(best.pattern) and rule.allow):
      best = rule
  return best.allow if best else True
