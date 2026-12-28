"""The base of the corporate request bodies."""

from pydantic import ConfigDict

from api.common.zod import ZodModel


class StrictBody(ZodModel):
  """z.object(...).strict(): an unknown field is refused, never dropped (a personnummer never rides along)."""

  model_config = ConfigDict(extra="forbid")
