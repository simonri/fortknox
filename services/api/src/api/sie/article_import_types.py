"""The article match route's request limits (src/lib/import/articles/types.ts). They live apart from the rest of the
importer's types (api.sie.articles.types) because api.common.api_schemas reads them."""

# The keys one POST /api/import/articles/match takes, by count and by size: the browser sends a larger file in batches.
# With the request held to 2 MB the answer stays near 72 bytes per key plus the request, about 3.4 MB at the row cap.
ARTICLE_MATCH_MAX_ROWS = 20_000
ARTICLE_MATCH_MAX_BYTES = 2 * 1024 * 1024
