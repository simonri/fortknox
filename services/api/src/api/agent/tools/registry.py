"""The process-wide registry the assistant reads its tools from (port of src/lib/agent/tools/registry.ts).

api.mcp registers a loader at import, never the tools: the first lookup runs the loaders, so a route that never asks for a tool
loads none. In a core-only build nothing is registered and every lookup finds nothing."""

import asyncio
from collections.abc import Awaitable, Callable, Iterable, Sequence

from api.agent.tools.types import AgentTool
from api.companies.member_permissions.doors import DoorRule

type AgentToolLoader = Callable[[], Awaitable[Sequence[AgentTool]]]
# The permission door a tool goes through, as the integration that defines it classifies it.
type AgentToolDoorResolver = Callable[[AgentTool], DoorRule | None]


class AgentToolRegistry:
  def __init__(self) -> None:
    self._tools: dict[str, AgentTool] = {}
    self._loaders: list[AgentToolLoader] = []
    # Shared by concurrent lookups so the loaders run once. Cleared when the load settles: on success the loaders are gone, on
    # failure they stay and the next lookup retries.
    self._loading: asyncio.Task[None] | None = None
    self._door_resolver: AgentToolDoorResolver | None = None

  def register(self, tool: AgentTool) -> None:
    self._tools[tool.name] = tool

  def register_many(self, tools: Iterable[AgentTool]) -> None:
    for tool in tools:
      self.register(tool)

  def register_loader(self, loader: AgentToolLoader) -> None:
    if loader not in self._loaders:
      self._loaders.append(loader)

  async def get(self, name: str) -> AgentTool | None:
    await self._ensure_loaded()
    return self._tools.get(name)

  async def get_many(self, names: Iterable[str]) -> list[AgentTool]:
    """The tools of those names, in their order; an unknown one is left out."""
    await self._ensure_loaded()
    return [self._tools[name] for name in names if name in self._tools]

  def register_door_resolver(self, resolver: AgentToolDoorResolver) -> None:
    self._door_resolver = resolver

  def door_of(self, tool: AgentTool) -> DoorRule | None:
    """A tool's door, or None when none classified it. A door only feeds the permission shadow, which skips an unclassified
    tool, so a resolver that raises is one too."""
    try:
      return self._door_resolver(tool) if self._door_resolver else None
    except Exception:
      return None

  def clear(self) -> None:
    self._tools.clear()
    self._loaders.clear()
    self._loading = None
    self._door_resolver = None

  async def _ensure_loaded(self) -> None:
    if not self._loaders:
      return
    if self._loading is None:
      self._loading = asyncio.create_task(self._run_loaders())
    # Shielded: a request that is cancelled does not cancel the load the others wait for.
    await asyncio.shield(self._loading)

  async def _run_loaders(self) -> None:
    try:
      batch = list(self._loaders)
      results = await asyncio.gather(*(load() for load in batch))
      for loader, tools in zip(batch, results, strict=True):
        self.register_many(tools)
        if loader in self._loaders:
          self._loaders.remove(loader)
    finally:
      self._loading = None


agent_tool_registry = AgentToolRegistry()


def register_agent_tool_loader(loader: AgentToolLoader) -> None:
  """What an integration calls: hand over a loader, not the tools, so the module that defines them loads only when needed."""
  agent_tool_registry.register_loader(loader)


def register_agent_tool_door_resolver(resolver: AgentToolDoorResolver) -> None:
  agent_tool_registry.register_door_resolver(resolver)
