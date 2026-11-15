"""Request schemas of the /user routes (ports of the Zod schemas in src/app/api/user/*/route.ts)."""

from typing import Annotated, Literal

from pydantic import ConfigDict, Field

from api.common.zod import ZBool, ZInt, ZodModel, ZString, gte, lte, max_len, min_len, regex, uuid


class LocaleBody(ZodModel):
  locale: Literal["sv", "en"]


class PreferencesBody(ZodModel):
  """`.strict()` and at least one preference."""

  model_config = ConfigDict(extra="forbid")

  hide_assistant_fab: ZBool | None = None
  auto_logout: ZBool | None = None


class ProfileBody(ZodModel):
  full_name: Annotated[ZString, min_len(1), max_len(100)]


# ── ui-state ─────────────────────────────────────────────────────────────────────────────────────────────────

type _Coord = Annotated[ZInt, gte(-8000), lte(16000)]
type _Size = Annotated[ZInt, gte(280), lte(4000)]

# z.string().datetime(): ISO 8601 in UTC (Z), seconds and fraction optional.
_ISO_DATETIME = r"^\d{4}-(?:0[1-9]|1[0-2])-(?:0[1-9]|[12]\d|3[01])T(?:[01]\d|2[0-3]):[0-5]\d(?::[0-5]\d(?:\.\d+)?)?Z$"


class _Strict(ZodModel):
  model_config = ConfigDict(extra="forbid")


class NavFolds(_Strict):
  # `register` shadows BaseModel.register, so the field is spelled with an alias.
  register_: ZBool | None = Field(None, alias="register")
  bokslut: ZBool | None = None


class FloatRect(_Strict):
  x: _Coord
  y: _Coord
  w: _Size
  h: _Size


class AgentPanel(_Strict):
  mode: Literal["docked", "floating"] | None = None
  dock_width: Annotated[ZInt, gte(320), lte(1600)] | None = None
  float: FloatRect | None = None


class TxColumns(_Strict):
  hidden: Annotated[list[Annotated[ZString, max_len(32)]], max_len(16)] | None = None


class UiStateBody(_Strict):
  # Retired with the Standard layout: still accepted in their old shapes, never stored.
  shell: Literal["v1", "v2"] | None = None
  nav_collapsed: ZBool | None = None
  nav_folds: NavFolds | None = None
  create_mode: dict[str, Annotated[ZString, max_len(64)]] | None = None
  agent_panel: AgentPanel | None = None
  trial_expired_ack: dict[Annotated[ZString, uuid()], Annotated[ZString, regex(_ISO_DATETIME)]] | None = None
  tx_columns: TxColumns | None = None
