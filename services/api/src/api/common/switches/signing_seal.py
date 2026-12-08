"""SIGNING_SEAL_*: the seal a signed document gets (the PKCS#12 file, its password and the timestamp authorities). Port of
src/lib/env/signing-seal.ts. Off while none is set; all three or it is incomplete and names what is missing."""

from typing import Literal, TypedDict

from api.common.js_regex import js_re
from api.common.switches._env import Env, process_env
from api.common.whatwg_url import url_href, url_protocol
from api.common.zod import js_trim

_WHITESPACE = js_re(r"\s+", "g")


class SigningSealOff(TypedDict):
  state: Literal["off"]


class SigningSealIncomplete(TypedDict):
  state: Literal["incomplete"]
  missing: list[str]


class SigningSealOn(TypedDict):
  state: Literal["on"]
  p12Base64: str
  password: str
  timestampUrls: list[str]


type SigningSealConfig = SigningSealOff | SigningSealIncomplete | SigningSealOn


def _http_urls(raw: str | None) -> list[str]:
  urls: list[str] = []
  for part in (raw or "").split(","):
    value = js_trim(part)
    if not value:
      continue
    if url_protocol(value) in ("http:", "https:"):
      href = url_href(value)
      if href is not None and href not in urls:
        urls.append(href)
  return urls


def signing_seal_config(env: Env | None = None) -> SigningSealConfig:
  source = process_env(env)
  p12_base64 = _WHITESPACE.sub("", source.get("SIGNING_SEAL_P12_BASE64") or "")
  password = source.get("SIGNING_SEAL_P12_PASSWORD") or ""
  raw_urls = source.get("SIGNING_SEAL_TSA_URLS")
  timestamp_urls = _http_urls(raw_urls)
  if not p12_base64 and not password and not js_trim(raw_urls or ""):
    return {"state": "off"}
  missing = [
    *([] if p12_base64 else ["SIGNING_SEAL_P12_BASE64"]),
    *([] if password else ["SIGNING_SEAL_P12_PASSWORD"]),
    *([] if timestamp_urls else ["SIGNING_SEAL_TSA_URLS"]),
  ]
  if missing:
    return {"state": "incomplete", "missing": missing}
  return {"state": "on", "p12Base64": p12_base64, "password": password, "timestampUrls": timestamp_urls}
