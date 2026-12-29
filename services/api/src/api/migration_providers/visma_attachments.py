"""A Visma eAccounting (Spiris) customer invoice's own PDF: the invoice as Visma rendered it, which the document import
keeps as the imported invoice's archived copy (port of src/lib/providers/visma/attachments.ts, ported early by
import_export.api.03).

GET /customerinvoices/{invoiceId}/pdf answers JSON naming a temporary, anonymous link to the file in Visma's storage:
`TemporaryUrl`, `Url` in Visma's older answers. The link is read without our token, and only when it points into Visma's
own storage over https, so the answer can never send the download anywhere else. Scope: ea:sales.
"""

from typing import Any, Final

import httpx

from api.common.abort import AbortSignal
from api.common.execution_budget import fetch_in_execution_budget
from api.common.fetch_with_timeout import is_timeout_error
from api.common.js_error import js_trim
from api.common.safe_fetch import read_body_with_cap
from api.common.whatwg_url import url_href
from api.mailer.community_templates import encode_uri_component
from api.migration_providers.provider_http import BinaryResource
from api.migration_providers.provider_retry import RetryOptions, with_retry
from api.migration_providers.visma_client import VismaClient

VISMA_STORAGE_DOMAIN: Final = "vismaonline.com"

_DOWNLOAD_TIMEOUT_MS = 30_000
_MAX_INVOICE_PDF_BYTES = 20 * 1024 * 1024
"""An invoice PDF is a few hundred kB; a body far above that is not one."""


class VismaFileDownloadError(Exception):
  """A failed read of the temporary link: an expired link, a storage outage. Not a VismaApiError, because it says nothing
  about the connection or its rights: the import counts it as one invoice that did not come, never as a refusal of the
  register."""

  def __init__(self, message: str, status_code: int | None) -> None:
    super().__init__(message)
    self.status_code = status_code


def visma_temporary_file_url(answer: Any) -> str | None:
  """The temporary link in Visma's answer, or None when it names none inside its storage."""
  if not isinstance(answer, dict):
    return None
  temporary, older = answer.get("TemporaryUrl"), answer.get("Url")
  raw = temporary if isinstance(temporary, str) and js_trim(temporary) else older if isinstance(older, str) else ""
  href = url_href(js_trim(raw))
  if href is None:
    return None
  try:
    url = httpx.URL(href)
  except httpx.InvalidURL:
    return None
  if url.scheme != "https" or url.userinfo:
    return None
  return href if url.host == VISMA_STORAGE_DOMAIN or url.host.endswith(f".{VISMA_STORAGE_DOMAIN}") else None


def _retryable_download(error: Exception, _attempt: int) -> bool:
  if is_timeout_error(error):
    return True
  status = error.status_code if isinstance(error, VismaFileDownloadError) else None
  return status is not None and (status == 429 or status >= 500)


_RETRY = RetryOptions(max_attempts=3, initial_delay_ms=1000, should_retry=_retryable_download)


async def fetch_visma_invoice_pdf(client: VismaClient, access_token: str, invoice_id: str) -> BinaryResource:
  """The invoice's PDF bytes, by Visma's invoice id (the migration's source id)."""
  url = visma_temporary_file_url(await client.get(access_token, f"/customerinvoices/{encode_uri_component(invoice_id)}/pdf"))
  if url is None:
    raise VismaFileDownloadError("VISMA_INVOICE_PDF_LINK_MISSING", None)

  async def download() -> BinaryResource:
    # A redirect could leave Visma's storage: not followed.
    response = await fetch_in_execution_budget(url, {"redirect": "error", "signal": AbortSignal.timeout(_DOWNLOAD_TIMEOUT_MS)})
    if not response.is_success:
      raise VismaFileDownloadError(f"VISMA_INVOICE_PDF_DOWNLOAD_FAILED: {response.status_code}", response.status_code)
    content = await read_body_with_cap(response, _MAX_INVOICE_PDF_BYTES)
    if content is None:
      raise VismaFileDownloadError("VISMA_INVOICE_PDF_TOO_LARGE", response.status_code)
    return BinaryResource(content, response.headers.get("Content-Type"))

  return await with_retry(download, _RETRY)
