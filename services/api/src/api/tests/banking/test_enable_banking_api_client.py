"""Port of src/extensions/general/enable-banking/lib/__tests__/api-client.test.ts (103 cases): the Enable Banking client
(api.open_banking.api_client) over a replaced `fetch`.

As in the TS, the transport is the test's: `fetch_module.fetch` answers from a queue (or a per-test implementation)
and records each call, the way the TS spied on `globalThis.fetch`. The JWT signer the TS mocked is mcp's
get_authorization_header (a stub until mcp lands), and its has_signing_credentials answers True unless a case says the
instance cannot sign; bankConnectorMode, which the TS drove through env vars, is mcp's
too and is replaced by the TS rule over a per-test env (a connector key and no own Enable Banking credentials route
through the proxy). Sleeps are recorded and skipped where the TS used fake timers; console.warn/error are the
structlog warning/error lines. normalizeBankTransactionCode (mcp) runs with its TS body while it is a stub.
"""

import asyncio
import json
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from email.utils import format_datetime
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from api.common import fetch as fetch_module
from api.common.error_messages import is_swedish_user_message
from api.common.fetch_with_timeout import is_timeout_error
from api.mcp import service as connect
from api.open_banking import api_client
from api.open_banking.api_client import (
  BANK_NOT_CONFIGURED_MESSAGE,
  AspspUnavailableError,
  SessionExpiredError,
  convert_transaction,
  create_session,
  delete_session,
  extract_bban,
  get_account_balance,
  get_account_balances,
  get_all_transactions_with_raw,
  get_aspsps,
  parse_retry_after,
  probe_session_health,
  start_authorization,
)
from api.settings import settings
from api.tests.banking.eb_fakes import fake_connect_codes
from structlog.testing import capture_logs


def resp(status: int = 200, body: Any = None, headers: dict[str, str] | None = None) -> httpx.Response:
  """`new Response(body, { status, headers })`: a string body as it is, anything else as JSON."""
  content = body if isinstance(body, str) else json.dumps(body)
  return httpx.Response(status, content=(content or "").encode(), headers=headers or {})


def ok_json(body: Any) -> httpx.Response:
  return resp(200, body, {"Content-Type": "application/json"})


class Transport:
  """The replaced fetch: `queue` answers in order (a raised value is thrown), else `impl` builds every answer."""

  def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
    self.calls: list[tuple[str, dict[str, Any]]] = []
    self.queue: list[Any] = []
    self.impl: Callable[[], Any] | None = None
    self.sleeps: list[float] = []
    self.env: dict[str, str] = {}
    self.jwt_calls = 0
    self.signs = True

    async def fetch(url: str, init: dict[str, Any] | None = None) -> httpx.Response:
      self.calls.append((url, dict(init or {})))
      answer = self.queue.pop(0) if self.queue else (self.impl() if self.impl else None)
      if asyncio.iscoroutine(answer):
        answer = await answer
      if isinstance(answer, BaseException):
        raise answer
      assert answer is not None, f"unexpected fetch {url}"
      return answer

    async def sleep(seconds: float) -> None:
      self.sleeps.append(seconds)

    def bank_connector_mode(company_id: str | None = None) -> dict[str, str] | None:
      """src/lib/connect/instance/upstreams.ts' rule over the test env: a connector key and no own credentials."""
      key = self.env.get("GNUBOK_CONNECTOR_KEY")
      own = self.env.get("ENABLE_BANKING_APP_ID") or self.env.get("ENABLE_BANKING_APP_ID_PRODUCTION")
      if not key or own:
        return None
      return {"baseUrl": f"{self.env.get('GNUBOK_CONNECT_URL', 'https://connect.accounted.se')}/api/connect/bank", "key": key}

    def get_authorization_header() -> str:
      self.jwt_calls += 1
      return "Bearer test-jwt-token"

    monkeypatch.setattr(fetch_module, "fetch", fetch)
    monkeypatch.setattr(api_client, "asyncio", SimpleNamespace(sleep=sleep, timeout=asyncio.timeout))
    monkeypatch.setattr(connect, "bank_connector_mode", bank_connector_mode)
    monkeypatch.setattr(connect, "get_authorization_header", get_authorization_header)
    # The direct base (the TS pinned ENABLE_BANKING_API_URL; the production variant wins when set).
    monkeypatch.setattr(settings, "ENABLE_BANKING_API_URL_PRODUCTION", "")
    monkeypatch.setattr(settings, "ENABLE_BANKING_API_URL", "https://api.enablebanking.com")
    monkeypatch.setattr(connect, "has_signing_credentials", lambda: self.signs)
    fake_connect_codes(monkeypatch)

  @property
  def urls(self) -> list[str]:
    return [url for url, _ in self.calls]

  def last(self) -> tuple[str, dict[str, Any], dict[str, str]]:
    url, init = self.calls[-1]
    return url, init, dict(init.get("headers") or {})


@pytest.fixture
def t(monkeypatch: pytest.MonkeyPatch) -> Transport:
  return Transport(monkeypatch)


def warnings(logs: list[dict[str, Any]]) -> list[dict[str, Any]]:
  return [entry for entry in logs if entry["log_level"] == "warning"]


def errors(logs: list[dict[str, Any]]) -> list[dict[str, Any]]:
  return [entry for entry in logs if entry["log_level"] == "error"]


async def raised(awaitable: Any) -> BaseException:
  try:
    await awaitable
  except Exception as error:
    return error
  raise AssertionError("expected a raise")


ASPSP_ERROR_BODY = '{"code":400,"message":"Error interacting with ASPSP","detail":"Unknown error","error":"ASPSP_ERROR"}'


# ── Timeout ───────────────────────────────────────────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
class TestTimeout:
  async def test_aborts_fetch_after_timeout(self, t: Transport, monkeypatch: pytest.MonkeyPatch) -> None:
    # A hanging request: the request timeout fires (each attempt; the retries end in the same timeout).
    monkeypatch.setattr(api_client, "FETCH_TIMEOUT_S", 0.05)

    async def hang() -> httpx.Response:
      await asyncio.sleep(10)
      raise AssertionError("never answers")

    t.impl = hang
    with pytest.raises(TimeoutError):
      await get_account_balances("acc-1")


# ── Balance-type selection ────────────────────────────────────────────────────────────────────────────────────────


def balances_response(balances: list[Any]) -> httpx.Response:
  return ok_json({"balances": balances})


@pytest.mark.asyncio
class TestGetAccountBalance:
  async def test_returns_booked_closing_booked_plus_available_interim_available_from_one_response(self, t: Transport) -> None:
    t.queue.append(
      balances_response(
        [
          {"balance_type": "interimAvailable", "balance_amount": {"amount": "900.50", "currency": "SEK"}},
          {"balance_type": "closingBooked", "balance_amount": {"amount": "1000.00", "currency": "SEK"}, "reference_date": "2026-09-01"},
        ]
      )
    )
    assert await get_account_balance("acc-1") == {"amount": 1000, "referenceDate": "2026-09-01", "type": "closingBooked", "available": 900.5}
    assert len(t.calls) == 1

  async def test_accepts_iso_20022_codes_clbd_itav_case_insensitively(self, t: Transport) -> None:
    t.queue.append(
      balances_response(
        [
          {"balance_type": "ITAV", "balance_amount": {"amount": "450.25", "currency": "SEK"}},
          {"balance_type": "CLBD", "balance_amount": {"amount": "500.00", "currency": "SEK"}, "reference_date": "2026-09-01"},
        ]
      )
    )
    result = await get_account_balance("acc-1")
    assert result is not None
    assert result["amount"] == 500
    assert result["available"] == 450.25

  async def test_returns_available_null_when_the_bank_reports_no_available_type(self, t: Transport) -> None:
    t.queue.append(
      balances_response([{"balance_type": "closingBooked", "balance_amount": {"amount": "1000.00", "currency": "SEK"}, "reference_date": "2026-09-01"}])
    )
    assert await get_account_balance("acc-1") == {"amount": 1000, "referenceDate": "2026-09-01", "type": "closingBooked", "available": None}

  async def test_falls_back_to_the_first_balance_for_booked_never_to_an_available_type_by_preference(self, t: Transport) -> None:
    # Only an unknown type: the pre-existing first-entry fallback applies.
    t.queue.append(
      balances_response([{"balance_type": "somethingElse", "balance_amount": {"amount": "42.00", "currency": "SEK"}, "reference_date": "2026-08-31"}])
    )
    assert await get_account_balance("acc-1") == {"amount": 42, "referenceDate": "2026-08-31", "type": "somethingElse", "available": None}

  async def test_prefers_interim_booked_itbd_over_the_generic_first_entry_fallback(self, t: Transport) -> None:
    t.queue.append(
      balances_response(
        [
          {"balance_type": "somethingElse", "balance_amount": {"amount": "1.00", "currency": "SEK"}},
          {"balance_type": "ITBD", "balance_amount": {"amount": "3.00", "currency": "SEK"}, "reference_date": "2026-09-01"},
        ]
      )
    )
    result = await get_account_balance("acc-1")
    assert result is not None and result["amount"] == 3

  async def test_dates_the_balance_only_with_the_banks_own_day_never_with_today(self, t: Transport) -> None:
    t.queue.append(balances_response([{"balance_type": "ITBD", "balance_amount": {"amount": "3.00", "currency": "SEK"}}]))
    assert await get_account_balance("acc-1") == {"amount": 3, "referenceDate": None, "type": "ITBD", "available": None}

  async def test_returns_null_never_a_fabricated_0_when_the_bank_reports_no_balances_at_all(self, t: Transport) -> None:
    t.queue.append(balances_response([]))
    assert await get_account_balance("acc-1") is None

  async def test_prefers_expected_over_the_first_entry_when_closing_booked_is_missing(self, t: Transport) -> None:
    t.queue.append(
      balances_response(
        [
          {"balance_type": "other", "balance_amount": {"amount": "1.00", "currency": "SEK"}},
          {"balance_type": "expected", "balance_amount": {"amount": "2.00", "currency": "SEK"}, "reference_date": "2026-09-01"},
        ]
      )
    )
    result = await get_account_balance("acc-1")
    assert result is not None and result["amount"] == 2

  # crm#1767: a PayPal wallet (account currency 'XXX', stored as SEK) reports one balance per currency it holds.

  async def test_never_picks_a_balance_in_another_currency_than_the_account(self, t: Transport) -> None:
    t.queue.append(
      balances_response(
        [
          {"balance_type": "closingBooked", "balance_amount": {"amount": "1149.22", "currency": "USD"}, "reference_date": "2026-11-09"},
          {"balance_type": "interimAvailable", "balance_amount": {"amount": "99.00", "currency": "USD"}},
          {"balance_type": "closingBooked", "balance_amount": {"amount": "310.40", "currency": "sek"}, "reference_date": "2026-11-09"},
          {"balance_type": "interimAvailable", "balance_amount": {"amount": "300.00", "currency": "SEK"}},
        ]
      )
    )
    assert await get_account_balance("acc-1", None, "SEK") == {
      "amount": Decimal("310.4"),
      "referenceDate": "2026-11-09",
      "type": "closingBooked",
      "available": 300,
    }

  async def test_returns_null_when_every_balance_is_in_another_currency_than_the_account(self, t: Transport) -> None:
    t.queue.append(
      balances_response(
        [
          {"balance_type": "closingBooked", "balance_amount": {"amount": "1149.22", "currency": "EUR"}},
          {"balance_type": "other", "balance_amount": {"amount": "5.00", "currency": "USD"}},
        ]
      )
    )
    assert await get_account_balance("acc-1", None, "SEK") is None

  async def test_keeps_a_balance_without_a_usable_currency_code_as_a_candidate(self, t: Transport) -> None:
    t.queue.append(
      balances_response(
        [
          {"balance_type": "closingBooked", "balance_amount": {"amount": "7.00", "currency": "XXX"}},
          {"balance_type": "closingBooked", "balance_amount": {"amount": "8.00", "currency": "EUR"}},
        ]
      )
    )
    result = await get_account_balance("acc-1", None, "SEK")
    assert result is not None and result["amount"] == 7

  async def test_does_not_filter_when_the_account_currency_is_not_a_usable_code(self, t: Transport) -> None:
    t.queue.append(balances_response([{"balance_type": "closingBooked", "balance_amount": {"amount": "8.00", "currency": "EUR"}}]))
    result = await get_account_balance("acc-1", None, "XXX")
    assert result is not None and result["amount"] == 8


# ── Retry ─────────────────────────────────────────────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
class TestRetry:
  async def test_retries_on_503_and_succeeds(self, t: Transport) -> None:
    t.queue += [resp(503, "Service Unavailable"), resp(503, "Service Unavailable"), ok_json({"balances": []})]
    assert await get_account_balances("acc-1") == []
    assert len(t.calls) == 3

  async def test_retries_on_abort_error_timeout_and_succeeds(self, t: Transport) -> None:
    t.queue += [TimeoutError(), ok_json({"aspsps": [{"name": "TestBank", "country": "SE"}]})]
    assert await get_aspsps("SE") == [{"name": "TestBank", "country": "SE"}]
    assert len(t.calls) == 2

  async def test_rethrows_a_transactions_read_whose_last_attempt_timed_out_as_the_abort_error(self, t: Transport) -> None:
    # The sync cron reads exactly this error as transient: it must not arrive wrapped into a message-only error.
    t.impl = lambda: TimeoutError()
    error = await raised(get_all_transactions_with_raw("acc-1", "2026-11-13", "2026-11-20"))
    assert isinstance(error, TimeoutError)
    assert is_timeout_error(error)
    assert len(t.calls) == 3

  async def test_does_not_retry_a_429_whose_body_signals_a_daily_quota(self, t: Transport) -> None:
    # PSD2 unattended consents cap balance calls per DAY: a retry a second later cannot succeed.
    t.queue.append(resp(429, '{"message":"Consent daily limit 4 is exceeded"}'))
    with pytest.raises(Exception, match=r"Failed to get account balances \(429\)"):
      await get_account_balances("acc-1")
    assert len(t.calls) == 1

  async def test_types_sveas_429_aspsp_rate_limit_exceeded_as_a_quota_after_one_call_with_no_body_in_the_log(self, t: Transport) -> None:
    body = json.dumps({"code": 429, "message": "limit for SE4550000000058398257466", "error": "ASPSP_RATE_LIMIT_EXCEEDED"})
    t.impl = lambda: resp(429, body)
    with capture_logs() as logs:
      error = await raised(get_all_transactions_with_raw("acc-1", "2026-06-01", "2026-06-07"))
    assert isinstance(error, AspspUnavailableError)
    assert (error.status, error.reason, error.rate_limit) == (429, "rate-limited", {"dailyQuota": True})
    assert "retryAfterSeconds" not in (error.rate_limit or {})
    assert len(t.calls) == 1
    retry_log = [entry for entry in warnings(logs) if "429 for " in entry["event"]]
    assert len(retry_log) == 1
    assert "SE45" not in json.dumps(retry_log, default=str)

  async def test_does_not_retry_a_429_without_retry_after(self, t: Transport) -> None:
    t.impl = lambda: resp(429, "Too Many Requests")
    with pytest.raises(Exception, match=r"Failed to get account balances \(429\)"):
      await get_account_balances("acc-1")
    assert len(t.calls) == 1

  async def test_does_not_retry_a_daily_quota_even_when_the_bank_names_a_short_retry_after(self, t: Transport) -> None:
    t.impl = lambda: resp(429, '{"message":"Consent daily limit 4 is exceeded"}', {"Retry-After": "1"})
    with pytest.raises(Exception, match=r"\(429\)"):
      await get_account_balances("acc-1")
    assert len(t.calls) == 1

  async def test_waits_out_a_short_retry_after_inside_the_request_then_succeeds(self, t: Transport) -> None:
    t.queue += [resp(429, "Too Many Requests", {"Retry-After": "2"}), ok_json({"balances": []})]
    assert await get_account_balances("acc-1") == []
    # The TS advanced fake timers 1999 ms (one call) then 1 ms (the retry): the request slept exactly the 2 s.
    assert t.sleeps == [2.0]
    assert len(t.calls) == 2

  async def test_does_not_sit_out_a_retry_after_longer_than_the_inline_budget_and_reads_an_http_date(self, t: Transport) -> None:
    in_two_hours = format_datetime(datetime.now(UTC) + timedelta(hours=2), usegmt=True)
    t.impl = lambda: resp(429, "Too Many Requests", {"Retry-After": in_two_hours})
    error = await raised(get_all_transactions_with_raw("acc-1", "2026-06-01", "2026-06-07"))
    assert len(t.calls) == 1
    assert isinstance(error, AspspUnavailableError)
    assert error.reason == "rate-limited"
    assert error.rate_limit is not None and error.rate_limit["dailyQuota"] is False
    assert 7100 < error.rate_limit["retryAfterSeconds"] <= 7200

  async def test_treats_a_malformed_retry_after_as_missing(self, t: Transport) -> None:
    t.impl = lambda: resp(429, "Too Many Requests", {"Retry-After": "soon"})
    error = await raised(get_all_transactions_with_raw("acc-1", "2026-06-01", "2026-06-07"))
    assert isinstance(error, AspspUnavailableError) and error.reason == "rate-limited"
    assert "retryAfterSeconds" not in (error.rate_limit or {})
    assert len(t.calls) == 1

  async def test_does_not_retry_on_400_errors(self, t: Transport) -> None:
    t.queue.append(resp(400, "Bad Request"))
    with pytest.raises(RuntimeError, match=r"Failed to get transactions \(400\)"):
      await get_all_transactions_with_raw("acc-1")
    assert len(t.calls) == 1


# ── Pagination cap ────────────────────────────────────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
class TestPaginationCap:
  async def test_stops_at_max_pagination_pages(self, t: Transport) -> None:
    t.impl = lambda: ok_json({"transactions": [{"transaction_amount": {"amount": "100", "currency": "SEK"}}], "continuation_key": "keep-going"})
    with capture_logs() as logs:
      result = await get_all_transactions_with_raw("acc-1", "2024-01-01", "2024-12-31")
    assert len(result["transactions"]) == 100
    assert len(t.calls) == 100
    assert any("Pagination cap reached" in entry["event"] for entry in warnings(logs))
    # The bank still had pages: the window is incomplete (PH 195).
    assert result["truncated"] is True

  async def test_reports_empty_pages_that_still_carry_a_continuation_key_as_truncated_not_as_an_empty_account(self, t: Transport) -> None:
    # PH 195: Swedbank answered a first import with empty pages that each carried a continuation key, past the cap.
    t.impl = lambda: ok_json({"transactions": [], "continuation_key": "still-fetching"})
    result = await get_all_transactions_with_raw("acc-1", "2025-10-20", "2026-10-20", "longest")
    assert result["transactions"] == []
    assert len(result["rawPages"]) == 100
    assert result["truncated"] is True

  async def test_a_last_page_without_a_continuation_key_is_a_complete_read_even_at_the_cap(self, t: Transport) -> None:
    t.queue += [ok_json({"transactions": [], "continuation_key": f"p{n + 1}"}) for n in range(1, 100)]
    t.queue.append(ok_json({"transactions": []}))
    with capture_logs() as logs:
      result = await get_all_transactions_with_raw("acc-1", "2025-10-20", "2026-10-20")
    assert len(t.calls) == 100
    assert result["truncated"] is False
    assert not any("Pagination cap reached" in entry["event"] for entry in warnings(logs))


# ── getAllTransactionsWithRaw ─────────────────────────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
class TestGetAllTransactionsWithRaw:
  async def test_returns_both_transactions_and_raw_pages(self, t: Transport) -> None:
    page1 = {"transactions": [{"transaction_amount": {"amount": "100", "currency": "SEK"}}], "continuation_key": "page2"}
    page2 = {"transactions": [{"transaction_amount": {"amount": "200", "currency": "SEK"}}]}
    t.queue += [ok_json(page1), ok_json(page2)]
    result = await get_all_transactions_with_raw("acc-1", "2024-01-01", "2024-12-31")
    assert len(result["transactions"]) == 2
    assert len(result["rawPages"]) == 2
    assert json.loads(result["rawPages"][0]) == page1
    assert json.loads(result["rawPages"][1]) == page2
    assert result["truncated"] is False

  async def test_appends_strategy_longest_to_the_request_url_when_supplied(self, t: Transport) -> None:
    t.queue.append(ok_json({"transactions": []}))
    await get_all_transactions_with_raw("acc-1", "2024-01-01", "2024-12-31", "longest")
    assert len(t.calls) == 1
    assert "strategy=longest" in t.urls[0]
    assert "date_from=2024-01-01" in t.urls[0]
    assert "date_to=2024-12-31" in t.urls[0]

  async def test_omits_the_strategy_param_when_not_supplied(self, t: Transport) -> None:
    t.queue.append(ok_json({"transactions": []}))
    await get_all_transactions_with_raw("acc-1", "2024-01-01", "2024-12-31")
    assert "strategy=" not in t.urls[0]

  async def test_falls_back_to_no_strategy_on_400_and_retries_the_same_page(self, t: Transport) -> None:
    t.queue += [resp(400, "Invalid strategy"), ok_json({"transactions": [{"transaction_amount": {"amount": "50", "currency": "SEK"}}]})]
    with capture_logs() as logs:
      result = await get_all_transactions_with_raw("acc-1", "2024-01-01", "2024-12-31", "longest")
    assert len(result["transactions"]) == 1
    assert len(t.calls) == 2
    assert "strategy=longest" in t.urls[0]
    assert "strategy=" not in t.urls[1]
    line = next(e for e in warnings(logs) if e["event"] == "[enable-banking] strategy rejected by API, retrying without strategy")
    assert line["strategy"] == "longest"

  async def test_narrows_date_from_when_the_aspsp_rejects_the_history_window(self, t: Transport) -> None:
    # Danske rejects a window beyond its ~90-day PSD2 limit with a blanket ASPSP_ERROR rather than clamping.
    t.queue += [
      resp(400, ASPSP_ERROR_BODY),  # strategy=longest, full 120-day window
      resp(400, ASPSP_ERROR_BODY),  # strategy dropped, still the full window
      ok_json({"transactions": [{"transaction_amount": {"amount": "42", "currency": "SEK"}}]}),  # 90 days: success
    ]
    with capture_logs() as logs:
      result = await get_all_transactions_with_raw("acc-1", "2026-02-07", "2026-06-07", "longest")
    assert len(result["transactions"]) == 1
    assert len(t.calls) == 3
    urls = t.urls
    assert "date_from=2026-02-07" in urls[0] and "strategy=longest" in urls[0]
    assert "date_from=2026-02-07" in urls[1] and "strategy=" not in urls[1]
    # 90 days before 2026-06-07.
    assert "date_from=2026-03-09" in urls[2] and "date_to=2026-06-07" in urls[2]
    line = next(e for e in warnings(logs) if e["event"] == "[enable-banking] ASPSP rejected history window, retrying with narrower date_from")
    assert (line["previousDateFrom"], line["nextDateFrom"]) == ("2026-02-07", "2026-03-09")

  async def test_steps_through_successive_narrower_windows_until_one_succeeds(self, t: Transport) -> None:
    t.queue += [resp(400, ASPSP_ERROR_BODY), resp(400, ASPSP_ERROR_BODY), resp(400, ASPSP_ERROR_BODY), ok_json({"transactions": []})]
    await get_all_transactions_with_raw("acc-1", "2026-02-07", "2026-06-07")
    assert len(t.calls) == 4
    for url, day in zip(t.urls, ("2026-02-07", "2026-03-09", "2026-04-08", "2026-05-08"), strict=True):
      assert f"date_from={day}" in url

  async def test_does_not_narrow_the_window_on_a_non_aspsp_400(self, t: Transport) -> None:
    t.queue.append(resp(400, '{"error":"INVALID_REQUEST"}'))
    with pytest.raises(Exception, match=r"Failed to get transactions \(400\)"):
      await get_all_transactions_with_raw("acc-1", "2026-02-07", "2026-06-07")
    # No strategy to drop and not an ASPSP error: fail fast, no retries.
    assert len(t.calls) == 1

  async def test_throws_once_every_narrower_window_is_exhausted(self, t: Transport) -> None:
    t.impl = lambda: resp(400, ASPSP_ERROR_BODY)
    failure = await raised(get_all_transactions_with_raw("acc-1", "2026-02-07", "2026-06-07"))
    assert isinstance(failure, AspspUnavailableError)
    assert "Failed to get transactions (400)" in str(failure)
    # Every narrower window refused too: the bank is refusing, not the width.
    assert failure.reason == "ladder-exhausted"
    # full window + 90 + 60 + 30 = 4 attempts, then give up.
    assert len(t.calls) == 4

  async def test_reports_the_requested_and_the_effective_date_from_and_whether_the_window_was_narrowed(self, t: Transport) -> None:
    t.queue += [resp(400, ASPSP_ERROR_BODY), ok_json({"transactions": []})]
    result = await get_all_transactions_with_raw("acc-1", "2026-02-07", "2026-06-07")
    assert (result["requestedDateFrom"], result["effectiveDateFrom"], result["narrowed"]) == ("2026-02-07", "2026-03-09", True)

  async def test_reports_narrowed_false_when_the_first_call_succeeds(self, t: Transport) -> None:
    t.queue.append(ok_json({"transactions": []}))
    result = await get_all_transactions_with_raw("acc-1", "2026-02-07", "2026-06-07")
    assert (result["requestedDateFrom"], result["effectiveDateFrom"], result["narrowed"]) == ("2026-02-07", "2026-02-07", False)


@pytest.mark.asyncio
class TestAcceptedHistoryWidth:
  """Issue #2202: ASPSP_ERROR is the same string for "too wide" and "the bank is refusing right now"; what the
  account has accepted before tells them apart."""

  async def test_a_rejected_window_no_wider_than_the_accepted_width_stops_after_one_call(self, t: Transport) -> None:
    t.impl = lambda: resp(400, ASPSP_ERROR_BODY)
    # 2026-02-07 .. 2026-06-07 is 120 days; the bank has answered 120 before.
    failure = await raised(get_all_transactions_with_raw("acc-1", "2026-02-07", "2026-06-07", None, {"acceptedHistoryDays": 120}))
    assert isinstance(failure, AspspUnavailableError)
    assert failure.reason == "window-already-accepted"
    assert failure.date_from == "2026-02-07"
    assert len(t.calls) == 1

  async def test_a_rejected_wider_window_jumps_straight_to_the_accepted_width_then_stops(self, t: Transport) -> None:
    t.impl = lambda: resp(400, ASPSP_ERROR_BODY)
    # Accepted 54 days before; asking for 120. No 90/60/30 ladder walk.
    failure = await raised(get_all_transactions_with_raw("acc-1", "2026-02-07", "2026-06-07", None, {"acceptedHistoryDays": 54}))
    assert isinstance(failure, AspspUnavailableError)
    assert failure.reason == "window-already-accepted"
    assert len(t.calls) == 2
    assert "date_from=2026-02-07" in t.urls[0]
    assert "date_from=2026-04-14" in t.urls[1]  # 54 days before 2026-06-07

  async def test_a_rejected_wider_window_that_succeeds_at_the_accepted_width_is_reported_as_narrowed_to_it(self, t: Transport) -> None:
    t.queue += [resp(400, ASPSP_ERROR_BODY), ok_json({"transactions": []})]
    result = await get_all_transactions_with_raw("acc-1", "2026-02-07", "2026-06-07", None, {"acceptedHistoryDays": 54})
    assert (result["effectiveDateFrom"], result["narrowed"]) == ("2026-04-14", True)
    assert len(t.calls) == 2

  async def test_still_drops_an_unsupported_strategy_before_judging_the_window(self, t: Transport) -> None:
    t.impl = lambda: resp(400, ASPSP_ERROR_BODY)
    failure = await raised(get_all_transactions_with_raw("acc-1", "2026-02-07", "2026-06-07", "longest", {"acceptedHistoryDays": 120}))
    assert isinstance(failure, AspspUnavailableError)
    # strategy=longest, then the same window without strategy, then stop.
    assert len(t.calls) == 2


# ── getAllTransactionsWithRaw: 422 WRONG_TRANSACTIONS_PERIOD ──────────────────────────────────────────────────────

WRONG_PERIOD_BODY = (
  '{"code":422,"message":"Wrong transactions period requested","detail":{"message":"Invalid date range requested"},"error":"WRONG_TRANSACTIONS_PERIOD"}'
)


@pytest.mark.asyncio
class TestWrongTransactionsPeriod:
  """On 2026-10-28 Nordea answered a normal 7-day window with this 422 for two hours, then served the same windows
  again. As a plain error it parked every connection in 'error', a state the cron never selects again."""

  async def test_a_refused_window_the_account_has_answered_before_is_the_bank_being_unavailable(self, t: Transport) -> None:
    t.impl = lambda: resp(422, WRONG_PERIOD_BODY)
    with capture_logs() as logs:
      failure = await raised(get_all_transactions_with_raw("acc-1", "2026-10-21", "2026-10-28", None, {"acceptedHistoryDays": 7}))
    assert isinstance(failure, AspspUnavailableError)
    assert (failure.status, failure.reason, failure.date_from) == (422, "window-already-accepted", "2026-10-21")
    assert len(t.calls) == 1
    assert errors(logs) == []
    line = next(e for e in warnings(logs) if "treating the bank as unavailable" in e["event"])
    assert (line["status"], line["dateFrom"], line["dateTo"]) == (422, "2026-10-21", "2026-10-28")

  async def test_a_refused_window_wider_than_the_accepted_width_is_narrowed_to_it(self, t: Transport) -> None:
    t.queue += [resp(422, WRONG_PERIOD_BODY), ok_json({"transactions": []})]
    result = await get_all_transactions_with_raw("acc-1", "2026-09-28", "2026-10-28", None, {"acceptedHistoryDays": 7})
    assert (result["requestedDateFrom"], result["effectiveDateFrom"], result["narrowed"]) == ("2026-09-28", "2026-10-21", True)
    assert "date_from=2026-10-21" in t.urls[1]
    assert "date_to=2026-10-28" in t.urls[1]

  async def test_without_an_accepted_width_a_window_no_ladder_rung_narrows_stops_after_one_call(self, t: Transport) -> None:
    t.impl = lambda: resp(422, WRONG_PERIOD_BODY)
    failure = await raised(get_all_transactions_with_raw("acc-1", "2026-10-21", "2026-10-28"))
    assert isinstance(failure, AspspUnavailableError)
    assert (failure.status, failure.reason) == (422, "ladder-exhausted")
    assert len(t.calls) == 1

  async def test_drops_an_unsupported_strategy_before_judging_the_window(self, t: Transport) -> None:
    t.queue += [resp(422, WRONG_PERIOD_BODY), ok_json({"transactions": []})]
    result = await get_all_transactions_with_raw("acc-1", "2026-10-21", "2026-10-28", "longest", {"acceptedHistoryDays": 7})
    assert result["narrowed"] is False
    assert "strategy=longest" in t.urls[0]
    assert "strategy=" not in t.urls[1]

  async def test_any_other_422_still_fails_as_before(self, t: Transport) -> None:
    t.impl = lambda: resp(422, '{"code":422,"error":"SOMETHING_ELSE"}')
    failure = await raised(get_all_transactions_with_raw("acc-1", "2026-10-21", "2026-10-28", None, {"acceptedHistoryDays": 7}))
    assert not isinstance(failure, AspspUnavailableError)
    assert "Failed to get transactions (422)" in str(failure)
    assert len(t.calls) == 1


# ── getAllTransactionsWithRaw: typed 429 and no mid-pagination rewrite ────────────────────────────────────────────


@pytest.mark.asyncio
class TestGetAllTransactionsWithRawFallbacks:
  async def test_types_a_429_as_a_rate_limit_with_the_quota_kind_and_retry_after(self, t: Transport) -> None:
    # An untyped 429 used to reach the cron as a plain Error, which parks the connection in 'error'.
    t.impl = lambda: resp(429, '{"message":"Consent daily limit 4 is exceeded"}', {"Retry-After": "120"})
    error = await raised(get_all_transactions_with_raw("acc-1", "2026-06-01", "2026-06-07"))
    assert isinstance(error, AspspUnavailableError)
    assert (error.status, error.reason, error.rate_limit) == (429, "rate-limited", {"dailyQuota": True, "retryAfterSeconds": 120})

  async def test_does_not_rewrite_the_query_mid_pagination(self, t: Transport) -> None:
    t.queue += [
      ok_json({"transactions": [{"transaction_amount": {"amount": "5", "currency": "SEK"}}], "continuation_key": "page2"}),
      resp(400, ASPSP_ERROR_BODY),  # page 2 fails
    ]
    # A continuation_key is scoped to its window, so page 2 must not narrow: it fails fast instead.
    with pytest.raises(Exception, match=r"Failed to get transactions \(400\)"):
      await get_all_transactions_with_raw("acc-1", "2026-02-07", "2026-06-07")
    assert len(t.calls) == 2


# ── JWT cache ─────────────────────────────────────────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
class TestJwtCache:
  async def test_reuses_cached_token_within_validity_window(self, t: Transport) -> None:
    # The TS case only checked that the mocked jwt module exposes its cache reset (the cache's own tests are mcp's,
    # lib/connect/upstreams/enable-banking-jwt.ts). Here: the client asks mcp's get_authorization_header on every
    # direct request, so that cache, not a copy held by the client, decides when a token is minted.
    t.queue += [ok_json({"balances": []}), ok_json({"balances": []})]
    await get_account_balances("acc-1")
    await get_account_balances("acc-1")
    assert t.jwt_calls == 2
    assert all(dict(init["headers"])["Authorization"] == "Bearer test-jwt-token" for _, init in t.calls)


# ── convertTransaction ────────────────────────────────────────────────────────────────────────────────────────────


def make_tx(**overrides: Any) -> dict[str, Any]:
  return {"transaction_amount": {"amount": "250.00", "currency": "SEK"}, "credit_debit_indicator": "DBIT", "booking_date": "2024-06-15", **overrides}


class TestConvertTransaction:
  @pytest.fixture(autouse=True)
  def _codes(self, monkeypatch: pytest.MonkeyPatch) -> None:
    fake_connect_codes(monkeypatch)

  def test_dates_a_booking_or_value_time_with_an_offset_on_the_swedish_day_it_fell_on(self) -> None:
    out = convert_transaction(make_tx(booking_date="2026-08-31T22:01:00Z", value_date="2026-09-01T00:01:00+02:00"), "SEK")
    assert (out["date"], out["booking_date"], out["value_date"]) == ("2026-09-01", "2026-09-01", "2026-09-01")

  def test_keeps_every_field_of_a_full_transaction_that_the_ledger_stores(self) -> None:
    tx = {
      "entry_reference": "ENTRY-1",
      "transaction_id": "TX-DETAILS-1",
      # Read raw by the sync to skip entries that are not booked; never stored.
      "status": "BOOK",
      "booking_date": "2025-03-10",
      "value_date": "2025-03-11",
      # Read by the sync to date a BOOK entry sent without booking_date (crm#1767); never stored.
      "transaction_date": "2025-03-09",
      "transaction_amount": {"amount": "12500.00", "currency": "SEK"},
      "credit_debit_indicator": "CRDT",
      "creditor_name": "Vårt Bolag AB",
      "creditor_account": {"iban": "SE3550000000054910000003"},
      "creditor_account_additional_identification": [],
      "creditor": {"name": "Vårt Bolag AB"},
      "debtor_name": "Kund AB",
      "debtor_account": {"iban": "SE4550000000058398257466"},
      "debtor_account_additional_identification": [],
      "debtor": {"name": "Kund AB"},
      "remittance_information": ["Faktura 1001"],
      "reference_number": " 1001000000017 ",
      "reference_number_schema": "SEBG",
      "merchant_category_code": "5411",
      "bank_transaction_code": {"description": "Incoming", "code": "PMNT", "sub_code": "RCDT"},
      "proprietary_bank_transaction_code": "BG",
    }
    assert convert_transaction(tx, "SEK") == {
      "id": "ENTRY-1",
      "date": "2025-03-11",
      "booking_date": "2025-03-10",
      "value_date": "2025-03-11",
      "provider_transaction_id": "ENTRY-1",
      "amount": 12500,
      "currency": "SEK",
      "description": "Faktura 1001",
      "counterparty_name": "Kund AB",
      "counterparty_account": "SE4550000000058398257466",
      "reference": "1001000000017",
      "merchant_category_code": "5411",
      "bank_transaction_code": "PMNT/RCDT",
      "proprietary_bank_transaction_code": "BG",
    }

  def test_falls_back_to_transaction_id_for_the_bank_id_and_leaves_absent_fields_unset(self) -> None:
    out = convert_transaction(make_tx(transaction_id="TX-ONLY"), "SEK")
    assert out["provider_transaction_id"] == "TX-ONLY"
    assert "reference" not in out
    assert "value_date" not in out

  def test_uses_remittance_information_when_present(self) -> None:
    assert convert_transaction(make_tx(remittance_information=["Faktura 123", " "]), "SEK")["description"] == "Faktura 123"

  def test_falls_back_to_the_counterparty_name_when_remittance_is_empty(self) -> None:
    assert convert_transaction(make_tx(remittance_information=["   "], creditor_name="Telia AB"), "SEK")["description"] == "Telia AB"

  def test_derives_a_swedish_label_from_bank_transaction_code_when_remittance_and_counterparty_are_both_absent(self) -> None:
    # MCC 5411 wins (most specific).
    tx = make_tx(bank_transaction_code="PMNT-CCRD-POSD", merchant_category_code="5411")
    assert convert_transaction(tx, "SEK")["description"] == "Inköp dagligvaror"

  def test_uses_the_iso_family_label_when_only_bank_transaction_code_is_present(self) -> None:
    assert convert_transaction(make_tx(bank_transaction_code="PMNT/CCRD"), "SEK")["description"] == "Kortköp"

  def test_falls_back_to_the_swedish_neutral_never_english_unknown_when_nothing_is_recognized(self) -> None:
    assert convert_transaction(make_tx(), "SEK")["description"] == "Okänd transaktion"

  def test_carries_the_iso_codes_through_onto_the_converted_transaction(self) -> None:
    out = convert_transaction(make_tx(bank_transaction_code="PMNT/RCDT", proprietary_bank_transaction_code="XB"), "SEK")
    assert out["bank_transaction_code"] == "PMNT/RCDT"
    assert out["proprietary_bank_transaction_code"] == "XB"

  def test_flattens_the_object_shaped_bank_transaction_code_to_a_string(self) -> None:
    out = convert_transaction(make_tx(bank_transaction_code={"description": "Card purchase", "code": "PMNT", "sub_code": "CCRD"}), "SEK")
    assert out["bank_transaction_code"] == "PMNT/CCRD"
    assert out["description"] == "Kortköp"

  def test_keeps_the_description_when_the_aspsp_sends_no_iso_code_and_labels_from_it(self) -> None:
    out = convert_transaction(make_tx(bank_transaction_code={"description": "Card purchase", "code": None, "sub_code": None}), "SEK")
    assert out["bank_transaction_code"] == "Card purchase"
    assert out["description"] == "Kortköp"

  def test_drops_an_empty_object_instead_of_storing_its_json(self) -> None:
    out = convert_transaction(
      make_tx(
        bank_transaction_code={"description": "", "code": None, "sub_code": None},
        proprietary_bank_transaction_code={"description": None, "code": None, "sub_code": None},
      ),
      "SEK",
    )
    assert "bank_transaction_code" not in out
    assert "proprietary_bank_transaction_code" not in out
    assert out["description"] == "Okänd transaktion"

  def test_reads_a_swedish_bban_counterparty_from_other_identification(self) -> None:
    tx = make_tx(credit_debit_indicator="CRDT", debtor_account={"other": {"identification": "50001234567", "scheme_name": "BBAN"}})
    assert convert_transaction(tx, "SEK")["counterparty_account"] == "50001234567"

  def test_prefers_iban_over_a_domestic_identifier_and_a_bankgiro_from_the_additional_list_over_nothing(self) -> None:
    with_iban = make_tx(creditor_account={"iban": "SE4550000000058398257466", "other": {"identification": "1234567", "scheme_name": "BGNR"}})
    assert convert_transaction(with_iban, "SEK")["counterparty_account"] == "SE4550000000058398257466"
    bg_only = make_tx(creditor_account_additional_identification=[{"identification": "5050-1234", "scheme_name": "BGNR"}])
    assert convert_transaction(bg_only, "SEK")["counterparty_account"] == "5050-1234"

  def test_takes_a_supplementary_iban_over_a_primary_bban_and_never_persists_a_card_pan_or_other_non_account_scheme(self) -> None:
    bban_with_iban = make_tx(
      creditor_account={"other": {"identification": "50001234567", "scheme_name": "BBAN"}},
      creditor_account_additional_identification=[{"identification": "SE4550000000058398257466", "scheme_name": "IBAN"}],
    )
    assert convert_transaction(bban_with_iban, "SEK")["counterparty_account"] == "SE4550000000058398257466"
    card_only = make_tx(
      creditor_account={"other": {"identification": "4571********1234", "scheme_name": "CPAN"}},
      creditor_account_additional_identification=[{"identification": "12345", "scheme_name": "CUST"}],
    )
    assert "counterparty_account" not in convert_transaction(card_only, "SEK")


class TestExtractBban:
  def test_returns_the_primary_bban_without_whitespace(self) -> None:
    assert extract_bban({"account_id": {"other": {"identification": "5000 1234567", "scheme_name": "BBAN"}}}) == "50001234567"

  def test_falls_back_to_all_account_ids_when_the_primary_identifier_is_an_iban(self) -> None:
    account = {
      "account_id": {"iban": "SE4550000000058398257466"},
      "all_account_ids": [
        {"identification": "SE4550000000058398257466", "scheme_name": "IBAN"},
        {"identification": "50001234567", "scheme_name": "BBAN"},
      ],
    }
    assert extract_bban(account) == "50001234567"

  def test_is_undefined_when_the_aspsp_sent_no_bban(self) -> None:
    assert extract_bban({"account_id": {"iban": "SE4550000000058398257466"}}) is None
    assert extract_bban({"account_id": {"other": {"identification": "1234567", "scheme_name": "BGNR"}}}) is None


# ── probeSessionHealth: the nightly liveness check ────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
class TestProbeSessionHealth:
  def respond(self, t: Transport, status: int, body: Any) -> None:
    t.impl = lambda: resp(status, body)

  async def test_reports_alive_for_an_authorized_session(self, t: Transport) -> None:
    self.respond(t, 200, {"session_id": "s1", "status": "AUTHORIZED"})
    assert await probe_session_health("s1") == "alive"

  async def test_reports_dead_for_a_session_the_bank_closed(self, t: Transport) -> None:
    self.respond(t, 200, {"session_id": "s1", "status": "CLOSED"})
    assert await probe_session_health("s1") == "dead"

  async def test_reports_dead_when_the_session_record_is_gone(self, t: Transport) -> None:
    self.respond(t, 404, {"message": "Not found"})
    assert await probe_session_health("s1") == "dead"

  async def test_reports_dead_on_a_401_carrying_a_session_expiry_signal(self, t: Transport) -> None:
    self.respond(t, 401, {"error": "SESSION_EXPIRED"})
    assert await probe_session_health("s1") == "dead"

  async def test_reports_unknown_for_an_unrecognized_status_rather_than_expiring_a_live_connection(self, t: Transport) -> None:
    self.respond(t, 200, {"session_id": "s1", "status": "SOMETHING_NEW"})
    assert await probe_session_health("s1") == "unknown"

  async def test_reports_unknown_on_a_bare_401(self, t: Transport) -> None:
    self.respond(t, 401, "Unauthorized")
    assert await probe_session_health("s1") == "unknown"

  async def test_reports_unknown_when_the_request_itself_fails(self, t: Transport) -> None:
    t.impl = lambda: RuntimeError("network down")
    assert await probe_session_health("s1") == "unknown"


# ── Connector mode (a self-host routes upstream through the hosted bank proxy) ───────────────────────────────────


@pytest.mark.asyncio
class TestConnectorMode:
  @pytest.fixture(autouse=True)
  def _connector_env(self, t: Transport) -> None:
    # A self-host with a connector key and no own Enable Banking credentials.
    t.env.update({"GNUBOK_CONNECTOR_KEY": "gnubok_ck_testsecret", "GNUBOK_CONNECT_URL": "https://app.test.example", "ENABLE_BANKING_APP_ID": ""})

  async def test_routes_reads_through_the_proxy_with_the_connector_key_never_the_eb_jwt(self, t: Transport) -> None:
    t.impl = lambda: ok_json({"aspsps": []})
    await get_aspsps("SE")
    url, _, headers = t.last()
    assert "https://app.test.example/api/connect/bank/aspsps" in url
    assert headers["Authorization"] == "Bearer gnubok_ck_testsecret"
    assert "jwt" not in headers["Authorization"]
    # The JWT signer must not run: the instance holds no EB private key.
    assert t.jwt_calls == 0

  async def test_sends_x_connector_company_on_auth_so_the_proxy_can_meter_the_company_quota(self, t: Transport) -> None:
    t.impl = lambda: ok_json({"url": "https://bank/auth", "authorization_id": "a1"})
    await start_authorization("Bank", "SE", "https://instance.test/callback", "oauth-state-1", "business", None, "company-42")
    url, init, headers = t.last()
    assert url == "https://app.test.example/api/connect/bank/auth"
    assert init["method"] == "POST"
    assert headers["X-Connector-Company"] == "company-42"
    assert headers["Authorization"] == "Bearer gnubok_ck_testsecret"

  async def test_sends_prefilled_credentials_with_autosubmit_off_and_neither_field_when_there_is_nothing_to_prefill(self, t: Transport) -> None:
    t.impl = lambda: ok_json({"url": "https://bank/auth", "authorization_id": "a1"})
    await start_authorization(
      "Handelsbanken", "SE", "https://instance.test/callback", "oauth-state-1", "business", "BANKID", "company-42", {"companyId": "5544556672"}
    )
    with_credentials = json.loads(t.last()[1]["body"])
    assert with_credentials["credentials"] == {"companyId": "5544556672"}
    assert with_credentials["credentials_autosubmit"] is False
    assert with_credentials["auth_method"] == "BANKID"

    t.impl = lambda: ok_json({"url": "https://bank/auth", "authorization_id": "a2"})
    await start_authorization("Handelsbanken", "SE", "https://instance.test/callback", "oauth-state-2", "business", "BANKID", "company-42", {})
    without = json.loads(t.last()[1]["body"])
    assert "credentials" not in without
    assert "credentials_autosubmit" not in without

  async def test_retries_once_without_credentials_when_the_upstream_rejects_the_prefilled_ones_with_a_4xx(self, t: Transport) -> None:
    t.queue += [resp(400, '{"error":"companyId 8501011234 not accepted"}'), ok_json({"url": "https://bank/auth", "authorization_id": "a-retry"})]
    with capture_logs() as logs:
      result = await start_authorization(
        "Handelsbanken", "SE", "https://instance.test/callback", "oauth-state-1", "business", "BANKID", "company-42", {"companyId": "8501011234"}
      )
    assert result["authorization_id"] == "a-retry"
    assert len(t.calls) == 2
    first = json.loads(t.calls[0][1]["body"])
    second = json.loads(t.calls[1][1]["body"])
    assert first["credentials"] == {"companyId": "8501011234"}
    assert "credentials" not in second and "credentials_autosubmit" not in second
    assert second["state"] == "oauth-state-1"
    assert second["auth_method"] == "BANKID"
    # The warning names the keys, never the value (a sole trader's is a personnummer).
    assert "8501011234" not in json.dumps(warnings(logs), default=str)

  async def test_does_not_retry_a_5xx_and_the_failure_log_never_carries_the_credential_value(self, t: Transport) -> None:
    # An upstream that echoes the submitted value back in its body.
    t.impl = lambda: resp(503, "companyId 8501011234 not accepted")
    with capture_logs() as logs, pytest.raises(Exception, match="503"):
      await start_authorization(
        "Handelsbanken", "SE", "https://instance.test/callback", "oauth-state-1", "business", "BANKID", "company-42", {"companyId": "8501011234"}
      )
    assert len(t.calls) == 1
    logged = json.dumps(errors(logs), default=str)
    assert "8501011234" not in logged
    assert "[redacted]" in logged

  async def test_binds_sessions_to_the_signed_connector_state_when_one_is_passed(self, t: Transport) -> None:
    t.impl = lambda: ok_json({"session_id": "s1", "accounts": [], "access": {"valid_until": "2027-01-01"}})
    await create_session("auth-code", "signed-connector-state")
    url, init, _ = t.last()
    assert url == "https://app.test.example/api/connect/bank/sessions"
    assert json.loads(init["body"]) == {"code": "auth-code", "connector_state": "signed-connector-state"}

  async def test_omits_connector_state_from_sessions_when_none_is_passed(self, t: Transport) -> None:
    t.impl = lambda: ok_json({"session_id": "s1", "accounts": [], "access": {"valid_until": "2027-01-01"}})
    await create_session("auth-code")
    assert json.loads(t.last()[1]["body"]) == {"code": "auth-code"}

  async def test_does_not_engage_when_the_instance_has_its_own_eb_credentials(self, t: Transport) -> None:
    t.env["ENABLE_BANKING_APP_ID"] = "own-app-id"
    t.impl = lambda: ok_json({"aspsps": []})
    await get_aspsps("SE")
    url, _, headers = t.last()
    # The direct Enable Banking base, never the connector proxy.
    assert "/api/connect/bank" not in url
    assert "enablebanking.com" in url
    assert headers["Authorization"] == "Bearer test-jwt-token"

  async def test_never_sends_x_connector_company_on_the_direct_path_even_with_company_id_passed(self, t: Transport) -> None:
    # Leaking the internal company UUID to the real Enable Banking API is a regression.
    t.env["ENABLE_BANKING_APP_ID"] = "own-app-id"
    t.impl = lambda: ok_json({"url": "https://bank/auth", "authorization_id": "a1"})
    await start_authorization("Bank", "SE", "https://instance.test/callback", "oauth-state-1", "business", None, "company-42")
    url, _, headers = t.last()
    assert "enablebanking.com" in url
    assert "X-Connector-Company" not in headers
    assert headers["Authorization"] == "Bearer test-jwt-token"

  async def test_still_routes_through_the_proxy_when_the_instance_cannot_sign_itself(self, t: Transport) -> None:
    t.signs = False
    t.impl = lambda: ok_json({"aspsps": []})
    await get_aspsps("SE")
    url, _, headers = t.last()
    assert "https://app.test.example/api/connect/bank/aspsps" in url
    # Connect reads the caller's contract version on every family.
    assert headers[connect.CONTRACT_VERSION_HEADER] == connect.CONTRACT_VERSION


# ── No route to Enable Banking at all (no connector key, no own client) ──────────────────────────────────────────


@pytest.mark.asyncio
class TestUnconfiguredBankUpstream:
  @pytest.fixture(autouse=True)
  def _cannot_sign(self, t: Transport) -> None:
    t.signs = False

  async def test_refuses_at_the_door_with_a_swedish_message_instead_of_signing(self, t: Transport) -> None:
    with pytest.raises(RuntimeError) as refused:
      await start_authorization("Nordea", "SE", "https://instance.test/cb", "state-1")
    assert str(refused.value) == BANK_NOT_CONFIGURED_MESSAGE
    # Nothing left the process, and the signer was never asked for a token it cannot mint.
    assert t.calls == []
    assert t.jwt_calls == 0

  async def test_refuses_a_half_set_own_client_even_with_a_connector_key(self, t: Transport) -> None:
    # One of the id/key settings takes the instance out of connector mode, and without the other half it cannot sign.
    t.env.update({"GNUBOK_CONNECTOR_KEY": "gnubok_ck_testsecret", "GNUBOK_CONNECT_URL": "https://app.test.example", "ENABLE_BANKING_APP_ID": "own-app-id"})
    with pytest.raises(RuntimeError) as refused:
      await get_aspsps("SE")
    assert str(refused.value) == BANK_NOT_CONFIGURED_MESSAGE
    assert t.calls == []

  async def test_names_the_missing_variables_in_the_log_where_the_operator_reads_them(self, t: Transport) -> None:
    with capture_logs() as logs, pytest.raises(RuntimeError) as refused:
      await get_account_balances("acc-1")
    assert str(refused.value) == BANK_NOT_CONFIGURED_MESSAGE
    assert "ENABLE_BANKING_APP_ID" in json.dumps(errors(logs), default=str)

  async def test_names_no_environment_variable_the_message_is_what_a_user_reads(self) -> None:
    for needle in ("ENABLE_BANKING", "GNUBOK_", "environment variable"):
      assert needle not in BANK_NOT_CONFIGURED_MESSAGE
    # getErrorMessage passes a route's free-text error through only when it reads as Swedish written for the user.
    assert is_swedish_user_message(BANK_NOT_CONFIGURED_MESSAGE) is True


class TestHasSigningCredentials:
  """mcp's has_signing_credentials (ported ahead): both halves of an own client, either variant of each."""

  @pytest.mark.parametrize(
    ("values", "expected"),
    [
      ({}, False),
      ({"ENABLE_BANKING_APP_ID": "app"}, False),
      ({"ENABLE_BANKING_PRIVATE_KEY": "key"}, False),
      ({"ENABLE_BANKING_APP_ID": "app", "ENABLE_BANKING_PRIVATE_KEY": "key"}, True),
      ({"ENABLE_BANKING_APP_ID_PRODUCTION": "app", "ENABLE_BANKING_PRIVATE_KEY_PRODUCTION": "key"}, True),
    ],
  )
  def test_needs_the_app_id_and_the_key(self, monkeypatch: pytest.MonkeyPatch, values: dict[str, str], expected: bool) -> None:
    for name in ("ENABLE_BANKING_APP_ID", "ENABLE_BANKING_APP_ID_PRODUCTION", "ENABLE_BANKING_PRIVATE_KEY", "ENABLE_BANKING_PRIVATE_KEY_PRODUCTION"):
      monkeypatch.setattr(settings, name, values.get(name, ""))
    assert connect.has_signing_credentials() is expected


# ── Log levels for the two expected conditions (an expired consent, a session already gone) ──────────────────────


@pytest.mark.asyncio
class TestExpectedConditionLogLevels:
  async def test_logs_an_expired_bank_session_at_warn_and_still_throws_session_expired_error(self, t: Transport) -> None:
    t.impl = lambda: resp(401, {"code": "EXPIRED_SESSION"})
    with capture_logs() as logs, pytest.raises(SessionExpiredError, match="Bank session expired"):
      await get_all_transactions_with_raw("acc-1", "2024-01-01", "2024-12-31")
    assert warnings(logs)
    assert not errors(logs)

  async def test_still_logs_a_genuine_aspsp_failure_at_error(self, t: Transport) -> None:
    t.impl = lambda: resp(500, '{"message":"internal error"}')
    with capture_logs() as logs, pytest.raises(Exception, match="Failed to get transactions"):
      await get_all_transactions_with_raw("acc-1", "2024-01-01", "2024-12-31")
    assert errors(logs)

  async def test_logs_a_session_that_is_already_gone_at_enable_banking_at_warn(self, t: Transport) -> None:
    t.impl = lambda: resp(404, "")
    with capture_logs() as logs, pytest.raises(Exception, match="Failed to revoke session"):
      await delete_session("session-1")
    assert warnings(logs)
    assert not errors(logs)

  async def test_logs_a_400_closed_session_at_warn_the_session_is_already_gone(self, t: Transport) -> None:
    t.impl = lambda: resp(400, '{"code":400,"message":"Session is closed","error":"CLOSED_SESSION","detail":null}')
    with capture_logs() as logs, pytest.raises(Exception, match="Failed to revoke session"):
      await delete_session("session-1")
    assert warnings(logs)
    assert not errors(logs)

  async def test_still_logs_a_400_with_another_error_code_at_error_whatever_its_text_says_about_the_session(self, t: Transport) -> None:
    t.impl = lambda: resp(400, '{"code":400,"message":"Invalid session id","error":"WRONG_REQUEST_PARAMETERS","detail":null}')
    with capture_logs() as logs, pytest.raises(Exception, match="Failed to revoke session"):
      await delete_session("session-1")
    assert errors(logs)
    assert not warnings(logs)

  async def test_still_logs_an_unexpected_revoke_failure_at_error(self, t: Transport) -> None:
    t.impl = lambda: resp(500, '{"message":"boom"}')
    with capture_logs() as logs, pytest.raises(Exception, match="Failed to revoke session"):
      await delete_session("session-1")
    assert errors(logs)


class TestParseRetryAfter:
  NOW = datetime(2026, 9, 20, 10, tzinfo=UTC).timestamp() * 1000

  def test_reads_delay_seconds(self) -> None:
    assert parse_retry_after("120", self.NOW) == 120_000
    assert parse_retry_after(" 0 ", self.NOW) == 0

  def test_reads_an_http_date_relative_to_now_and_a_past_date_as_zero(self) -> None:
    assert parse_retry_after("Sun, 20 Sep 2026 10:30:00 GMT", self.NOW) == 30 * 60_000
    assert parse_retry_after("Sun, 20 Sep 2026 09:00:00 GMT", self.NOW) == 0

  def test_returns_null_for_missing_malformed_and_absurd_values(self) -> None:
    for value in (None, "", "soon", "-5", "1.5", "999999999", "Fri, 01 Jan 2100 00:00:00 GMT"):
      assert parse_retry_after(value, self.NOW) is None, value


# ── PSU headers: a read a person asked for is not a background read ──────────────────────────────────────────────

PSU = {"Psu-Ip-Address": "203.0.113.7", "Psu-User-Agent": "Mozilla/5.0 test"}


@pytest.mark.asyncio
class TestPsuHeaders:
  def sent(self, t: Transport, call: int) -> dict[str, str]:
    return dict(t.calls[call][1]["headers"])

  async def test_sends_the_person_on_a_transactions_read_when_one_is_given(self, t: Transport) -> None:
    t.queue.append(ok_json({"transactions": []}))
    await get_all_transactions_with_raw("acc-1", "2026-07-01", "2026-10-01", "longest", {"psu": PSU})
    headers = self.sent(t, 0)
    assert headers["Psu-Ip-Address"] == "203.0.113.7"
    assert headers["Psu-User-Agent"] == "Mozilla/5.0 test"
    assert headers["Authorization"] == "Bearer test-jwt-token"

  async def test_sends_no_psu_header_on_a_background_read(self, t: Transport) -> None:
    t.queue.append(ok_json({"transactions": []}))
    await get_all_transactions_with_raw("acc-1", "2026-07-01", "2026-10-01")
    assert not PSU.keys() & self.sent(t, 0).keys()

  async def test_reads_again_in_the_background_same_request_when_the_bank_refuses_the_psu_headers(self, t: Transport) -> None:
    refused = '{"code":422,"message":"PSU header psuIpAddress is not provided","error":"PSU_HEADER_NOT_PROVIDED"}'
    t.queue += [resp(422, refused), ok_json({"transactions": [{"transaction_amount": {"amount": "100", "currency": "SEK"}}]})]
    result = await get_all_transactions_with_raw("acc-1", "2026-07-01", "2026-10-01", "longest", {"psu": PSU})
    assert len(result["transactions"]) == 1
    assert result["narrowed"] is False
    assert len(t.calls) == 2
    # Strategy and window are untouched: the refusal was about the headers.
    assert t.urls[1] == t.urls[0]
    assert self.sent(t, 0)["Psu-Ip-Address"] == "203.0.113.7"
    assert not PSU.keys() & self.sent(t, 1).keys()

  async def test_still_answers_a_bank_rate_limit_as_one_when_the_person_was_sent(self, t: Transport) -> None:
    t.queue.append(resp(429, '{"code":429,"message":"Consent daily limit 4 is exceeded","error":"ASPSP_RATE_LIMIT_EXCEEDED"}'))
    error = await raised(get_all_transactions_with_raw("acc-1", "2026-07-01", "2026-10-01", None, {"psu": PSU}))
    assert isinstance(error, AspspUnavailableError)
    assert error.reason == "rate-limited"
    assert len(t.calls) == 1

  async def test_sends_the_person_on_a_balances_read_and_falls_back_to_the_background_on_a_refusal(self, t: Transport) -> None:
    t.queue += [
      resp(422, '{"code":422,"error":"PSU_HEADER_INVALID"}'),
      balances_response([{"balance_type": "closingBooked", "balance_amount": {"amount": "1500.00", "currency": "SEK"}}]),
    ]
    balance = await get_account_balance("acc-1", PSU)
    assert balance is not None and balance["amount"] == 1500
    assert len(t.calls) == 2
    assert self.sent(t, 0)["Psu-User-Agent"] == "Mozilla/5.0 test"
    assert "Psu-User-Agent" not in self.sent(t, 1)

  async def test_sends_no_psu_header_on_a_background_balances_read(self, t: Transport) -> None:
    t.queue.append(ok_json({"balances": []}))
    await get_account_balances("acc-1")
    assert "Psu-Ip-Address" not in self.sent(t, 0)
