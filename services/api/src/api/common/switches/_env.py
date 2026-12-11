"""The environment the switches read, and the per-company rollout list most of them share."""

from collections.abc import Iterator, Mapping
from typing import Literal

from api.common.zod import js_trim
from api.settings import settings

type Env = Mapping[str, str | None]
type Rollout = Literal["all"] | list[str]


class _SettingsEnv(Mapping[str, str | None]):
  """process.env as Fortknox has it: the settings field of the same name, read when asked."""

  def __getitem__(self, name: str) -> str | None:
    if not name.isupper() or not hasattr(settings, name):
      raise KeyError(name)
    value = getattr(settings, name)
    return value if isinstance(value, str) else None

  def __iter__(self) -> Iterator[str]:
    return iter(())

  def __len__(self) -> int:
    return 0


def process_env(env: Env | None) -> Env:
  return _SettingsEnv() if env is None else env


def company_ids(raw: str) -> list[str]:
  """`[...new Set(raw.toLowerCase().split(',').map((s) => s.trim()).filter(Boolean))]`."""
  return list(dict.fromkeys(part for part in (js_trim(s) for s in raw.lower().split(",")) if part))


def company_rollout(value: str | None) -> Rollout:
  """The shared rollout: unset or blank is nobody, `*` every company, else the listed ids (lowercased, each once)."""
  raw = js_trim(value) if value is not None else ""
  if not raw:
    return []
  if raw == "*":
    return "all"
  return company_ids(raw)


def in_rollout(rollout: Rollout, company_id: str) -> bool:
  return rollout == "all" or company_id.lower() in rollout
