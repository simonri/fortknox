"""A timestamptz as Accounted's PostgREST JSON carried it, shared by the events route and the webhook dispatcher."""

from datetime import UTC, datetime


def postgres_json_timestamptz(value: datetime) -> str:
  """A timestamptz as PostgREST's JSON carried it (Postgres to_json in a UTC session): ISO 8601 with a 'T', the fraction
  without trailing zeros (none when whole seconds), and a '+00:00' offset."""
  utc = value.astimezone(UTC)
  fraction = f".{utc.microsecond:06d}".rstrip("0").rstrip(".")
  return f"{utc:%Y-%m-%dT%H:%M:%S}{fraction}+00:00"
