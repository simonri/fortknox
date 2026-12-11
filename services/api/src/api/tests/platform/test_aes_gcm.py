"""Port of src/lib/crypto/__tests__/aes-gcm.test.ts (11).

Every value Accounted stored must still open. Each fixture was sealed by the code lib/crypto/aes-gcm.ts replaced
(2026-10-12), with the test keys below: none is a real secret. Where Fortknox has ported the caller (the OAuth flow
values, the MCP OAuth auth codes, BankID) the fixture is opened through that port, with Accounted's
SUPABASE_SERVICE_ROLE_KEY standing in for CREDENTIALS_ENCRYPTION_KEY, the secret the port derives from. The callers not
ported yet (the integrations' credential stores, mail tokens, the arcim handoff, provider migration payloads) are
opened with their key derivation spelled out here, as the TS case for Skatteverket does.
"""

import base64
import hashlib
import json
from datetime import UTC, datetime

import pytest
from api.auth import bankid, oauth_codes, oauth_flow_crypto
from api.common.aes_gcm import open_aes_gcm, seal_aes_gcm, sha256_key
from api.settings import settings

FIXTURES = {
  "cloudBackup": "erjLXccQo8i9LClAbH9_5AcyLSyxaYeqD6wEnujxCUKRf8hEK8Ur_YxRGcgaz_k",
  "mailDerived": "qzwPgp2wukYmJr-i22XO-Bbh-VPRAzCwbSyUiNjZH0b7ji30xhPO_HnEXjjXqw",
  "mailDedicated": "v2.-QDFoeg0O7lms7OIj33QNFRCN9hlD9wlJI-1-n7Iwmz95tXeTBXOFngRcY8Rs31FUA",
  "shopify": "RWmp0kMXQtSbCtFRjc2DTFVRWzSXtTTLGJGwUoVq36krvoEh7BnsEah9R0sFnrMW7w",
  "woocommerce": "xSRiMZVbniVrDTBNu6CAEPk2tigbYO5bleiyFYH67c0iKoKhwJBqENhatZdixHE",
  "zettle": "UKbOHO6uK8z6hWoeSSe7DPbbqi4McLdLZKIpuVO2kz2hsjAST-KoiQTTvg1jVNeW",
  "handoff": "v1:HZad11u_fD5qlVvDGHx_Uy8-QPPsBMjO3XURELJW28VitjlHogU9T818",
  "oauthFlow": "v1:iWnw8bmPJLiiezKPeLsk8Cxuyld7SErqm4Lr2O5Ti3j_1xhM6mxH",
  "oauthCode": "Y4UxQApXGv1O9wXxdPQVEYe6nWGha-t3av86bmyvsFU8bBL72kH1K2S4nyHXkEAJ5vetCNRbNQ-wABwGV-Uq5Lb9q1DOwKnuo4bOg_eHAiA0DCJVSgs3czGUt5Fn21IxP6KDS_Ecfh1OvhWMt24FfcHuTOyx2Odkxttu834JtpxHbQ0jTwbNCGwwkLeonbj-__luYySfXqQixKBTiCQa4bcbX0niwfX-tktnb5mZo8-yjAL1929lH0UwAgNcNALBeWxxKqF2n7D6",  # noqa: E501
  "whatsappPhone": "6a5161747fe2a204b76a25ab2e3ce7e13e8d5629aea73cc833f47f35092386a47455f9ec67434d",
  "bankid": "\\x19cbb84cc157730f3853e2d91046842a8d197a9fb11f7bd5a63cbdbb5199c58cea14c19c34906e57",
  "migrationPayload": "Uo+gbOAaSFQkPKNh9z1v3xfbZFTEZ8lgSUqBpD0VTQdX6I+xzxCK+Va6OpOCAetiynkLYSs=",
  "skatteverket": "ib18kHGNMXRgUhDel4cZgAS63Y1KQK-mUHVpiZJbaDG8L7p7KM2HPNdVtno",
}

ENV = {
  "SUPABASE_SERVICE_ROLE_KEY": "fixture-service-role-key",
  "MAIL_TOKEN_ENCRYPTION_KEY": "33" * 32,
  "SHOPIFY_CREDENTIALS_ENCRYPTION_KEY": "fixture-shopify-key",
  "WOOCOMMERCE_CREDENTIALS_ENCRYPTION_KEY": "fixture-woocommerce-key",
  "ZETTLE_CREDENTIALS_ENCRYPTION_KEY": "fixture-zettle-key",
  "SKATTEVERKET_TOKEN_ENCRYPTION_KEY": "fixture-skatteverket-key",
  "WHATSAPP_PHONE_ENCRYPTION_KEY": "11" * 32,
  "BANKID_ENCRYPTION_KEY": "22" * 32,
  "PERSONNUMMER_ENCRYPTION_KEY": "fixture-personnummer-key",
}


def b64url(value: str) -> bytes:
  return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


@pytest.fixture(autouse=True)
def _keys(monkeypatch: pytest.MonkeyPatch) -> None:
  monkeypatch.setattr(settings, "CREDENTIALS_ENCRYPTION_KEY", ENV["SUPABASE_SERVICE_ROLE_KEY"])
  monkeypatch.setattr(settings, "BANKID_ENCRYPTION_KEY", ENV["BANKID_ENCRYPTION_KEY"])


class TestAesGcm:
  def test_opens_what_it_seals_and_refuses_a_wrong_key_or_aad(self) -> None:
    key = sha256_key("k")
    sealed = seal_aes_gcm(key, "hemligt", "ctx")
    assert open_aes_gcm(key, sealed, "ctx") == "hemligt"
    with pytest.raises(Exception):  # noqa: B017 (any refusal, as toThrow())
      open_aes_gcm(sha256_key("other"), sealed, "ctx")
    with pytest.raises(Exception):  # noqa: B017
      open_aes_gcm(key, sealed, "other-ctx")

  def test_seals_with_a_fresh_iv_every_time(self) -> None:
    key = sha256_key("k")
    assert seal_aes_gcm(key, "x") != seal_aes_gcm(key, "x")


class TestValuesStoredByTheCodeAesGcmReplacedStillOpen:
  def test_cloud_backup_refresh_tokens(self) -> None:
    key = sha256_key("cloud-backup:v1:" + ENV["SUPABASE_SERVICE_ROLE_KEY"])
    assert open_aes_gcm(key, b64url(FIXTURES["cloudBackup"])) == "cloud-refresh-token"

  def test_mail_tokens_derived_v1_and_dedicated_key_v2(self) -> None:
    derived = sha256_key("mail-connections:v1:" + ENV["SUPABASE_SERVICE_ROLE_KEY"])
    assert open_aes_gcm(derived, b64url(FIXTURES["mailDerived"])) == "mail-refresh-token"
    dedicated = bytes.fromhex(ENV["MAIL_TOKEN_ENCRYPTION_KEY"])
    assert open_aes_gcm(dedicated, b64url(FIXTURES["mailDedicated"].removeprefix("v2."))) == "mail-refresh-token-v2"

  def test_webshop_credentials(self) -> None:
    assert open_aes_gcm(sha256_key(ENV["SHOPIFY_CREDENTIALS_ENCRYPTION_KEY"]), b64url(FIXTURES["shopify"])) == "shopify-client-secret"
    assert open_aes_gcm(sha256_key(ENV["WOOCOMMERCE_CREDENTIALS_ENCRYPTION_KEY"]), b64url(FIXTURES["woocommerce"])) == "woo-consumer-secret"
    assert open_aes_gcm(sha256_key(ENV["ZETTLE_CREDENTIALS_ENCRYPTION_KEY"]), b64url(FIXTURES["zettle"])) == "zettle-refresh-token"

  def test_oauth_handoff_and_flow_values_bound_to_their_context(self) -> None:
    handoff_key = sha256_key("arcim-migration:handoff:v1:" + ENV["SUPABASE_SERVICE_ROLE_KEY"])
    handoff = b64url(FIXTURES["handoff"].removeprefix("v1:"))
    assert open_aes_gcm(handoff_key, handoff, "consent-1") == "handoff-secret"
    with pytest.raises(Exception):  # noqa: B017
      open_aes_gcm(handoff_key, handoff, "consent-2")
    assert oauth_flow_crypto.decrypt_oauth_flow_value(FIXTURES["oauthFlow"], "flow-1") == "flow-secret"

  def test_mcp_oauth_auth_codes(self) -> None:
    # Before the fixture's 5-minute expiry.
    now = int(datetime(2026, 10, 12, 9, 0, tzinfo=UTC).timestamp() * 1000)
    payload = oauth_codes.decrypt_auth_code(FIXTURES["oauthCode"], now=now)
    assert payload is not None
    assert payload["userId"] == "user-1"
    assert payload["codeChallenge"] == "challenge"

  def test_whatsapp_phone_numbers_hex(self) -> None:
    key = bytes.fromhex(ENV["WHATSAPP_PHONE_ENCRYPTION_KEY"])
    assert open_aes_gcm(key, bytes.fromhex(FIXTURES["whatsappPhone"])) == "46701234567"

  def test_bankid_personnummer_bytea_hex(self) -> None:
    assert bankid.decrypt_stored_personal_number(FIXTURES["bankid"]) == "199001011234"

  def test_provider_migration_payloads_base64(self) -> None:
    # Node's scryptSync defaults: N=16384, r=8, p=1.
    key = hashlib.scrypt(ENV["PERSONNUMMER_ENCRYPTION_KEY"].encode(), salt=b"accounted-provider-migration-v1", n=16384, r=8, p=1, dklen=32)
    assert json.loads(open_aes_gcm(key, base64.b64decode(FIXTURES["migrationPayload"]))) == {"name": "Kund AB", "nr": 1}

  def test_skatteverket_tokens(self) -> None:
    key = sha256_key(ENV["SKATTEVERKET_TOKEN_ENCRYPTION_KEY"])
    assert open_aes_gcm(key, b64url(FIXTURES["skatteverket"])) == "skv-access-token"
