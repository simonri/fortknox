"""Taking inbox items out of the Inkorg (lib/inkorg/remove-items.ts, documents.api.07).

The server half: the bound one request takes, which lib/api/schemas.ts and POST /inkorg/items/remove read. The rest
of the file (the confirm's sentence, the batches, the summary) is the page's, in apps/web/src/lib/inkorg/remove-items.ts.
"""

# The most items one request takes; the page sends a larger selection in parts.
MAX_INBOX_ITEMS_PER_REMOVAL = 200
