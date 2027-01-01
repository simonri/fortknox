"""What an approval's executors and the Skatteverket integration agree on (port of src/lib/pending-operations/skatteverket-commit.ts).

Core reaches the integration only through the services it registers (api.integrations.registry), each called as
`service(session, user_id, company_id, params)`:

- commitSubmitVatDeclaration, commitSubmitAgi: `{ok: True, signing_url, ...}`, sent for signing and not filed; or `{ok: False, code,
  http_status, recoverable, error, details?}`. `recoverable`: the operation is fine and the connection, flag or quota is not, so it goes back
  to 'pending'; otherwise it is consumed. `details` is Skatteverket's own answer (a kontrollrapport), masked here before it leaves the server.
- commitBookSkattekontoRows: `{ok: True, results, summary}`, where a row's failure is data and never an exception; or the same refusal.
"""

from collections.abc import Mapping
from typing import Any

from api.salary.personnummer import mask_personnummer_in_text


def mask_personnummer_deep(value: Any) -> Any:
  """maskPersonnummerDeep: a deep copy with every personnummer in every string masked to YYYYMMDD-XXXX."""
  if isinstance(value, str):
    return mask_personnummer_in_text(value)
  if isinstance(value, list | tuple):
    return [mask_personnummer_deep(item) for item in value]
  if isinstance(value, Mapping):
    return {key: mask_personnummer_deep(item) for key, item in value.items()}
  return value


class SkatteverketRecoverableError(Exception):
  """A recoverable failure (integration disabled, no connection, rate limited): the dispatcher releases the claim back to 'pending' and
  answers the code, as it does for accounts missing from the chart."""

  def __init__(self, message: str, code: str, http_status: int) -> None:
    super().__init__(message)
    self.code = code
    self.http_status = http_status
