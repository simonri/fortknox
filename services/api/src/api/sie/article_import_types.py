"""The article register import (lib/import/articles/types.ts, import_export.api.06).

Typed stub: only what lib/api/schemas.ts reads at the f55bc8614 pin, ported early by platform.delta.03
(stubs/platform.csv).
"""

# The most rows one POST /api/import/articles/match takes; the client sends a larger file in batches.
ARTICLE_MATCH_MAX_ROWS = 20_000
