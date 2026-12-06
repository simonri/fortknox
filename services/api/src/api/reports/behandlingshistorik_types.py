"""The behandlingshistorik report's categories (lib/reports/behandlingshistorik-types.ts, reports.api.03).

Typed stub: only what lib/api/schemas.ts reads at the f55bc8614 pin, ported early by platform.delta.03
(stubs/platform.csv).
"""

from typing import Literal, get_args

type BehandlingshistorikCategory = Literal["verifikation", "kontoplan", "installningar", "period", "import", "atkomst", "arkiv", "beslut", "ovrigt"]
BEHANDLINGSHISTORIK_CATEGORIES: tuple[BehandlingshistorikCategory, ...] = get_args(BehandlingshistorikCategory.__value__)
