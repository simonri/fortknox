"""The URL builder half of src/lib/payments/orders/__tests__/return-url.test.ts (2 of its 6; the browser half, all 6, is
apps/web/src/lib/payments/orders/return-url.test.ts)."""

from api.transactions.payments.order_return_url import payment_signing_return_url


class TestPaymentSigningReturnUrl:
  def test_names_the_signing_on_the_betalningar_page_of_the_given_origin(self) -> None:
    assert payment_signing_return_url("https://app.accounted.se", "batch-1") == "https://app.accounted.se/payments?signing=batch-1"
    assert payment_signing_return_url("https://books.example.se/", "b/2") == "https://books.example.se/payments?signing=b%2F2"

  def test_names_the_signing_on_the_payment_signing_links_own_page_when_the_token_route_gives_it(self) -> None:
    url = payment_signing_return_url("https://app.accounted.se", "batch-1", "/betala/tok_en-1")
    assert url == "https://app.accounted.se/betala/tok_en-1?signing=batch-1"
