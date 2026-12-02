"""The byrå's own customer number for a client company (port of src/lib/clients/client-number.ts, tenancy.api.05;
ported early by tenancy.delta.01 for PUT /clients/{company_id}/client-number).

companies.byra_client_number (crm#1279): free text as the byrå writes it, NULL when unset. The limits mirror
companies_byra_client_number_check (migration 20261020083700): trimmed, 1 to 40 characters, one line.
"""

import re
from typing import Annotated

from api.common.zod import ZodModel, ZString, max_len, refine, transform, trim

CLIENT_NUMBER_MAX_LENGTH = 40

_CONTROL_CHARACTER = re.compile("[\u0000-\u001f\u007f-\u009f]")


class ClientNumberBodySchema(ZodModel):
  """Body of PUT /clients/{company_id}/client-number. Surrounding whitespace is dropped and an empty value clears the
  number, so the cell in the client list can send whatever the field holds."""

  client_number: (
    Annotated[
      ZString,
      trim(),
      max_len(CLIENT_NUMBER_MAX_LENGTH),
      refine(lambda value: not _CONTROL_CHARACTER.search(value), "One line, no control characters"),
      transform(lambda value: value or None),
    ]
    | None
  )
