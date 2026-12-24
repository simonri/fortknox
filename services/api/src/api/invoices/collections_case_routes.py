"""What the invoice collection routes share (src/lib/collections/case-routes.ts, invoicing.api.17).

Stubs (PLAN 4.10), needed by the invoice collection routes (invoicing.api.15).
"""

from typing import Any

from starlette.responses import Response

from api.common.port_stub import PortStub
from api.common.route_context import RouteContext


async def web_case_service_deps(ctx: RouteContext, env: Any) -> Any:
  """webCaseServiceDeps: the case services' dependencies for a person in the dashboard, with the company's gate facts."""
  raise PortStub("src/lib/collections/case-routes.ts:webCaseServiceDeps")


async def case_refusal_response(refusal: dict[str, Any], ctx: RouteContext) -> Response:
  """caseRefusalResponse: the paywall for a missing capability, the provider's own failure worded with its name, and the
  registry's sentence for anything else."""
  raise PortStub("src/lib/collections/case-routes.ts:caseRefusalResponse")
