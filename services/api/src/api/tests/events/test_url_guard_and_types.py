"""The webhook URL guard (src/lib/webhooks/url-guard.ts, no TS test of its own; ported early by events.api.01) and the
event payload contract (src/lib/events/types.ts)."""

from uuid import uuid4

import pytest
from api.events.types import CORE_EVENT_TYPES, EVENT_PAYLOADS, AccountDeleted, InvoicePaid, JournalEntryCommitted
from api.webhooks.service import DnsResolveError, DnsResolvers, WebhookUrlValidationError, WebhookUrlValidationOk, classify_address, validate_webhook_url


def resolvers(v4: list[str] | Exception, v6: list[str] | Exception) -> DnsResolvers:
  async def r4(host: str) -> list[str]:
    if isinstance(v4, Exception):
      raise v4
    return v4

  async def r6(host: str) -> list[str]:
    if isinstance(v6, Exception):
      raise v6
    return v6

  return DnsResolvers(resolve4=r4, resolve6=r6)


NODATA = DnsResolveError("queryAaaa ENODATA example.com", "ENODATA")


class TestValidateWebhookUrl:
  @pytest.mark.asyncio
  async def test_accepts_https_with_only_public_records(self) -> None:
    result = await validate_webhook_url("https://Example.com/hook", resolvers(["93.184.216.34"], ["2606:2800:220:1::"]))
    assert result == WebhookUrlValidationOk(hostname="example.com", resolved_addresses=["93.184.216.34", "2606:2800:220:1::"])

  @pytest.mark.asyncio
  async def test_refuses_an_unparsable_url_and_a_non_https_scheme(self) -> None:
    assert await validate_webhook_url("not a url") == WebhookUrlValidationError("invalid_url", "URL did not parse.")
    assert await validate_webhook_url("http://example.com/h", resolvers(["93.184.216.34"], NODATA)) == WebhookUrlValidationError(
      "non_https_scheme", "webhook_url must use https:// (got http:)."
    )

  @pytest.mark.asyncio
  async def test_refuses_when_any_record_is_unsafe_round_robin(self) -> None:
    result = await validate_webhook_url("https://mixed.example/h", resolvers(["93.184.216.34", "10.0.0.5"], NODATA))
    assert result == WebhookUrlValidationError("private_address", "Resolved address 10.0.0.5 for mixed.example is not publicly routable (private_address).")

  @pytest.mark.asyncio
  async def test_one_family_without_records_is_normal_both_is_no_dns_records(self) -> None:
    assert (await validate_webhook_url("https://v6.example/h", resolvers(NODATA, ["2001:4860::1"]))).ok is True
    none = DnsResolveError("queryA ENOTFOUND gone.example", "ENOTFOUND")
    assert await validate_webhook_url("https://gone.example/h", resolvers(none, NODATA)) == WebhookUrlValidationError(
      "no_dns_records", "No A/AAAA records for gone.example."
    )

  @pytest.mark.asyncio
  async def test_a_resolver_failure_with_nothing_resolved_is_dns_lookup_failed(self) -> None:
    result = await validate_webhook_url("https://slow.example/h", resolvers(DnsResolveError("queryA ETIMEOUT slow.example", "ETIMEOUT"), NODATA))
    assert result == WebhookUrlValidationError("dns_lookup_failed", "DNS lookup failed for slow.example: queryA ETIMEOUT slow.example")
    # A hard failure in one family does not matter when the other resolved.
    assert (await validate_webhook_url("https://ok.example/h", resolvers(["93.184.216.34"], RuntimeError("SERVFAIL")))).ok is True


  # Node's c-ares resolve4/resolve6 never read an IP literal as an address: a dotted quad is not found (ENOTFOUND) and
  # an IPv6 literal is a bad name (EBADNAME, a hard failure). The default resolvers answer before any lookup.
  @pytest.mark.asyncio
  @pytest.mark.parametrize("url", ["https://1.1.1.1/x", "https://0x01010101/", "https://127.0.0.1/hook", "https://10.0.0.1:8443/h"])
  async def test_an_ipv4_literal_has_no_dns_records(self, url: str) -> None:
    result = await validate_webhook_url(url)
    assert isinstance(result, WebhookUrlValidationError)
    assert result.reason == "no_dns_records"

  @pytest.mark.asyncio
  async def test_the_ipv4_literal_detail_names_the_serialized_host(self) -> None:
    assert await validate_webhook_url("https://0x01010101/") == WebhookUrlValidationError("no_dns_records", "No A/AAAA records for 1.1.1.1.")

  @pytest.mark.asyncio
  @pytest.mark.parametrize(("url", "host"), [("https://[::1]/", "[::1]"), ("https://[2606:4700:4700::1111]/x", "[2606:4700:4700::1111]")])
  async def test_an_ipv6_literal_is_dns_lookup_failed(self, url: str, host: str) -> None:
    assert await validate_webhook_url(url) == WebhookUrlValidationError("dns_lookup_failed", f"DNS lookup failed for {host}: queryAaaa EBADNAME {host}")

  @pytest.mark.asyncio
  async def test_the_default_resolvers_raise_nodes_codes_for_literals(self) -> None:
    from api.webhooks.service import _resolve4, _resolve6

    for resolve, syscall in ((_resolve4, "queryA"), (_resolve6, "queryAaaa")):
      for host, code in (("1.1.1.1", "ENOTFOUND"), ("127.0.0.1", "ENOTFOUND"), ("[::1]", "EBADNAME"), ("::1", "EBADNAME")):
        with pytest.raises(DnsResolveError) as raised:
          await resolve(host)
        assert raised.value.code == code
        assert str(raised.value) == f"{syscall} {code} {host}"


@pytest.mark.parametrize(
  ("address", "expected"),
  [
    ("169.254.169.254", "metadata_address"),
    ("169.254.1.1", "link_local_address"),
    ("127.0.0.1", "loopback_address"),
    ("0.1.2.3", "loopback_address"),
    ("10.1.2.3", "private_address"),
    ("172.16.0.1", "private_address"),
    ("172.31.255.255", "private_address"),
    ("172.32.0.1", "public"),
    ("192.168.1.1", "private_address"),
    ("100.64.0.1", "cgnat_address"),
    ("100.128.0.1", "public"),
    ("8.8.8.8", "public"),
    ("::1", "loopback_address"),
    ("::", "loopback_address"),
    ("::ffff:10.0.0.1", "private_address"),
    ("FD00::1", "private_address"),
    ("fe80::1", "link_local_address"),
    ("2606:4700::1111", "public"),
  ],
)
def test_classify_address(address: str, expected: str) -> None:
  assert classify_address(address) == expected


class TestPayloads:
  def test_every_core_event_type_has_a_payload_model(self) -> None:
    assert len(CORE_EVENT_TYPES) == 84
    assert all(EVENT_PAYLOADS[t].event_type == t for t in CORE_EVENT_TYPES)

  def test_ids_held_as_uuids_by_emit_sites_are_carried_as_strings(self) -> None:
    user_id, company_id = uuid4(), uuid4()
    payload = JournalEntryCommitted(entry={"id": "e1"}, user_id=user_id, company_id=company_id)  # type: ignore[arg-type]
    assert payload.to_wire() == {"entry": {"id": "e1"}, "userId": str(user_id), "companyId": str(company_id)}

  def test_wire_form_keeps_numbers_as_numbers_and_leaves_out_unset_optionals(self) -> None:
    from decimal import Decimal

    paid = InvoicePaid(
      invoice={"id": "i", "total": Decimal("1250.50")}, payment_amount=Decimal("1250.50"), payment_date="2026-05-01", user_id="u", company_id="c"
    )
    assert paid.to_wire() == {"invoice": {"id": "i", "total": 1250.5}, "paymentAmount": 1250.5, "paymentDate": "2026-05-01", "userId": "u", "companyId": "c"}
    assert AccountDeleted(user_id="u", deleted_at="2026-05-01T00:00:00.000Z").to_wire() == {"userId": "u", "deletedAt": "2026-05-01T00:00:00.000Z"}

  def test_money_fields_are_decimal_never_float(self) -> None:
    from decimal import Decimal

    money = {
      "invoice.paid": ["payment_amount"],
      "supplier_invoice.paid": ["payment_amount"],
      "reconciliation.signed_off": ["unexplained_difference"],
      "receipt.confirmed": ["business_total", "private_total"],
      "skattekonto.synced": ["balance_skv", "balance_kfm"],
      "skattekonto.balance.changed": ["previous_balance", "current_balance"],
      "skattekonto.transaction.upcoming": ["belopp_skatteverket"],
    }
    for event_type, fields in money.items():
      model = EVENT_PAYLOADS[event_type]
      for field in fields:
        annotation = model.model_fields[field].annotation
        assert annotation in (Decimal, Decimal | None), (event_type, field, annotation)

  @pytest.mark.parametrize("amount", ["1234.56", "0.1", "100", "-42.5"])
  def test_a_money_field_round_trips_through_the_event_log_json(self, amount: str) -> None:
    from decimal import Decimal

    from api.common.js_json import js_stringify, json_parse

    paid = InvoicePaid(invoice={"id": "i"}, payment_amount=Decimal(amount), payment_date="2026-05-01", user_id="u", company_id="c")
    stored = js_stringify(paid.to_wire())
    assert f'"paymentAmount":{amount}' in stored
    revived = InvoicePaid.model_validate(json_parse(stored))
    assert revived.payment_amount == Decimal(amount)
    assert isinstance(revived.payment_amount, Decimal)
    assert js_stringify(revived.to_wire()) == stored
