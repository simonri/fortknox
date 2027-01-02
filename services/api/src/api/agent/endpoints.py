"""The agent module's routes, one file per topic, all on api.agent.router."""

from api.agent import (
  categorize_endpoints,  # noqa: F401
  chat_endpoints,  # noqa: F401
  community_endpoints,  # noqa: F401
  conversations_endpoints,  # noqa: F401
  grants_endpoints,  # noqa: F401
  knowledge_endpoints,  # noqa: F401
  memory_endpoints,  # noqa: F401
  notices_endpoints,  # noqa: F401
  pending_operations_endpoints,  # noqa: F401
  pending_review_endpoints,  # noqa: F401
  questions_endpoints,  # noqa: F401
  skills_endpoints,  # noqa: F401
  wiki_endpoints,  # noqa: F401
  worklist_endpoints,  # noqa: F401
)
from api.agent.router import router

__all__ = ["router"]
