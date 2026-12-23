"""Size limits shared by every door that settles ONE bank row against several documents (port of
src/lib/reconciliation/limits.ts)."""

from api.auth.read_in_slices import ID_READ_CHUNK as ID_READ_CHUNK

MAX_ROWS_PER_REQUEST = 1000
"""lib/lists/collect-pages.ts: the rows PostgREST cut one select at, without an error."""

MAX_BANK_ROW_SPLIT = (MAX_ROWS_PER_REQUEST - 1) // 2
"""Most verifikat one bank row can be split across (the reconciliation 1:N link and the transactions-page link), and
most invoices one bank row can pay in a batch match. The largest such row is a ROT/RUT payout: Skatteverket pays every
beslut of the day in one transfer, one invoice per buyer. 200, sized to one payout of 138 verifikat (crm#1144), refused
three bundled begäran of up to 100 ärenden each (crm#1297).

The cap is what one verifikat can carry and still be read whole: a batch match books up to two lines per invoice (1510
or 2440, plus an öre or kursdifferens line) and one bank line, so 499 invoices make at most 999 lines. The
reconciliation view pages at MAX_ITEMS_LIMIT, below this, so it never offers a selection the server refuses."""

MAX_LINK_REQUEST_ENTRIES = 10_000
"""Most verifikat ids one links request may name across all its pairs: the bound that 200 pairs of at most 50 verifikat
gave before the split cap rose, kept so a larger split does not make the whole request, and its dry run, larger too."""
