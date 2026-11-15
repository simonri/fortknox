"""Re-record the tenancy.api.02 parity fixtures from Accounted (PLAN §6.2): the byrå KPI report numbers and the brand
color formats.

  docs/port/tools/parity/setup.sh                                   # once: the Accounted copy and its node_modules
  python3 -I docs/port/tools/parity/record_tenancy.py               # writes the *.expected.json.gz files

| Fixture (under tenancy/)                   | TS                                              | Python                                          |
| ------------------------------------------ | ----------------------------------------------- | ----------------------------------------------- |
| kpi_sum_buckets.expected.json.gz           | src/lib/byra/kpi-aggregate.ts#sumBuckets        | api.teams.kpi.sum_buckets                       |
| kpi_result_margin.expected.json.gz         | src/lib/byra/kpi-aggregate.ts#resultMargin      | api.teams.kpi.result_margin                     |
| kpi_merge_monthly_series.expected.json.gz  | src/lib/byra/kpi-aggregate.ts#mergeMonthlySeries | api.teams.kpi.merge_monthly_series             |
| kpi_resolve_period_preset.expected.json.gz | src/lib/byra/kpi-aggregate.ts#resolvePeriodPreset | api.teams.kpi.resolve_period_preset           |
| hex_to_hsl_triplet.expected.json.gz        | src/lib/branding/brand-style.ts#hexToHslTriplet | api.companies.brand_style.hex_to_hsl_triplet    |
| build_brand_vars_css.expected.json.gz      | src/lib/branding/brand-style.ts#buildBrandVarsCss | api.companies.brand_style.build_brand_vars_css |
| hsl_to_hex.expected.json.gz                | src/lib/branding/resolve.ts#hslToHex            | api.companies.branding.hsl_to_hex               |
| derive_chrome_color.expected.json.gz       | src/lib/branding/resolve.ts#deriveChromeColor   | api.companies.branding.derive_chrome_color      |

buildBrandVarsCss is what drives the private formatTriplet with HSL values that do not come from a hex color (the
sidebar tones at a fixed lightness, the dark-mode lift), so the half-up rounding of hue, saturation and lightness is
covered beyond what hexToHslTriplet reaches.

The inputs are seeded, so a re-record against the same Accounted commit reproduces the files byte for byte.
"""

import json
import math
import os
import random
import subprocess
import tempfile
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

HERE = Path(__file__).resolve().parent
RUN = HERE / "run.mjs"
TENANCY = HERE.parents[3] / "services/api/src/api/tests/parity/tenancy"
SEED = 20261116
UNDEFINED = {"$undefined": True}


def encode(x: object) -> object:
  if isinstance(x, float):
    if math.isnan(x):
      return {"$num": "NaN"}
    if math.isinf(x):
      return {"$num": "Infinity" if x > 0 else "-Infinity"}
    if x == 0:
      return {"$num": "-0" if math.copysign(1, x) < 0 else "0"}
  if isinstance(x, list):
    return [encode(v) for v in x]
  if isinstance(x, dict):
    return {k: encode(v) for k, v in x.items()}
  return x


def amount(rng: random.Random) -> float:
  """One monthly P&L amount as the reports RPC hands it over (a numeric read into a double)."""
  pick = rng.random()
  if pick < 0.3:
    return rng.randint(-10**9, 10**9) / 100
  if pick < 0.5:
    # Three decimals: a sum whose exact decimal value sits on a half öre while the double sum does not.
    return rng.randint(-10**7, 10**7) / 1000
  if pick < 0.65:
    return rng.choice([0.1, 0.2, 0.3, 0.7, 1.1, 2.675, 1.005, 0.005, 0.015, 19.99, 0.07]) * rng.choice([1, -1, 3, 10, 100])
  if pick < 0.75:
    return rng.choice([0.0, -0.0, 0.004, 0.005, -0.005, 0.0049999, 0.0050001])
  if pick < 0.9:
    return math.copysign(10 ** rng.uniform(-4, 9), rng.random() - 0.5)
  return float(rng.randint(-100_000, 100_000))


def bucket(rng: random.Random, year: int | None = None, month0: int | None = None) -> dict[str, object]:
  return {
    "year": year if year is not None else rng.randint(2023, 2027),
    "month0": month0 if month0 is not None else rng.randint(0, 11),
    "income": amount(rng),
    "expenses": amount(rng),
  }


def half_ore_pairs() -> list[list[float]]:
  """Amount lists whose decimal sum is an exact half öre (x.xx5) while the double sum may fall either side."""
  out: list[list[float]] = []
  for a, b in [(1.001, 0.004), (0.1, 0.205), (0.2, 0.105), (2.67, 0.005), (1.0, 0.005), (10.07, 0.005), (0.3, 0.015), (8.57, 0.005)]:
    out += [[a, b], [b, a], [-a, -b], [a, b, 0.1, -0.1], [0.1, 0.2, a, b]]
  for whole in (0, 1, 12, 999, 16073, 1_000_000):
    for cents in (0, 4, 29, 67, 99):
      base = whole + cents / 100
      out += [[base, 0.005], [base, 0.002, 0.003], [base, 0.001, 0.001, 0.003], [-base, -0.005]]
  out += [[0.1] * n for n in (3, 7, 10, 33)]
  out += [[0.1, 0.2], [0.1, 0.2, 0.3], [0.7, 0.1, 0.2], [-0.1, -0.2], [0.1, 0.2, -0.3]]
  return out


def sum_bucket_cases(rng: random.Random, n: int) -> list[list[object]]:
  out: list[list[object]] = [[[]]]
  for amounts in half_ore_pairs():
    out.append([[{"year": 2026, "month0": i % 12, "income": a, "expenses": -a / 2 if i % 2 else a * 3} for i, a in enumerate(amounts)]])
    out.append([[{"year": 2026, "month0": 0, "income": 0.0, "expenses": a} for a in amounts]])
  # Revenue below expenses (negative results), and zero revenue.
  out.append([[{"year": 2026, "month0": 0, "income": 100.0, "expenses": 250.505}]])
  out.append([[{"year": 2026, "month0": 0, "income": 0.0, "expenses": 0.1}, {"year": 2026, "month0": 1, "income": -0.0, "expenses": 0.2}]])
  while len(out) < n:
    out.append([[bucket(rng) for _ in range(rng.randint(1, 14))]])
  return out


def margin_cases(rng: random.Random, n: int) -> list[list[float]]:
  out = [
    [0.0, -500.0], [-0.0, 5.0], [0.0, 0.0], [200.0, 50.0], [300.0, 100.0], [3.0, 1.0], [3.0, -1.0], [7.0, 1.0], [-200.0, 50.0],
    [1.0, 0.000049999], [1.0, 0.00005], [1.0, -0.00005], [1.0, -0.00015], [100.0, 0.005], [100.0, -0.005], [0.01, 1e9], [1e-9, 1.0],
  ]
  while len(out) < n:
    revenue = rng.choice([0.0, rng.randint(-10**9, 10**9) / 100, math.copysign(10 ** rng.uniform(-2, 9), rng.random() - 0.3)])
    result = rng.choice([revenue * rng.uniform(-2, 1), rng.randint(-10**9, 10**9) / 100, revenue * rng.randint(-10000, 10000) / 10000 + 0.00005])
    out.append([revenue, result])
  return out


def iso(year: int, month0: int, day: int) -> str:
  return f"{year:04d}-{month0 + 1:02d}-{day:02d}"


def ranges(rng: random.Random) -> dict[str, str]:
  y = rng.randint(2023, 2027)
  m = rng.randint(0, 11)
  pick = rng.random()
  if pick < 0.25:
    span = 0
  elif pick < 0.5:
    span = rng.randint(1, 3)
  elif pick < 0.85:
    span = rng.randint(4, 30)
  else:
    span = -rng.randint(1, 5)  # inverted
  end = y * 12 + m + span
  return {"fromDate": iso(y, m, rng.randint(1, 28)), "toDate": iso(end // 12, end % 12, rng.randint(1, 28))}


def merge_cases(rng: random.Random, n: int) -> list[list[object]]:
  out: list[list[object]] = [
    [[], {"fromDate": "2026-01-01", "toDate": "2026-12-31"}],
    [[], {"fromDate": "2025-12-01", "toDate": "2026-01-15"}],
    [[], {"fromDate": "2026-05-01", "toDate": "2026-04-30"}],
    [[], {"fromDate": "1999-12-01", "toDate": "2000-02-01"}],
    [[], {"fromDate": "2099-11-01", "toDate": "2100-01-31"}],
  ]
  for amounts in half_ore_pairs():
    out.append([[{"year": 2026, "month0": 2, "income": a, "expenses": -a} for a in amounts], {"fromDate": "2026-01-01", "toDate": "2026-06-30"}])
    out.append([[{"year": 2025, "month0": 11, "income": a, "expenses": a} for a in amounts], {"fromDate": "2025-11-01", "toDate": "2026-01-31"}])
  while len(out) < n:
    range_ = ranges(rng)
    fy, fm = int(range_["fromDate"][:4]), int(range_["fromDate"][5:7]) - 1
    items = []
    for _ in range(rng.randint(0, 20)):
      idx = fy * 12 + fm + rng.randint(-3, 32)
      items.append(bucket(rng, idx // 12, idx % 12))
    out.append([items, range_])
  return out


def preset_cases(rng: random.Random, n: int) -> list[list[object]]:
  raws: list[object] = ["month", "quarter", "ytd", "12m", UNDEFINED, "", "YTD", "week", "12M", " month", "all"]
  days: list[date] = []
  for y in (2024, 2025, 2026, 2100, 1900, 2000):
    for m in range(1, 13):
      first = date(y, m, 1)
      days += [first, (first.replace(day=28) + timedelta(days=4)).replace(day=1) - timedelta(days=1)]
  days += [date(2024, 2, 29), date(1, 1, 1), date(1, 11, 30), date(999, 1, 5), date(9999, 12, 31)]
  out: list[list[object]] = []
  for d in days:
    for raw in raws:
      out.append([raw, {"$date": f"{d.isoformat()}T{rng.choice(['00:00:00.000', '12:00:00.000', '23:59:59.999'])}Z"}])
  while len(out) < n:
    d = date(1970, 1, 1) + timedelta(days=rng.randint(0, 60_000))
    out.append([rng.choice(raws), {"$date": datetime(d.year, d.month, d.day, rng.randint(0, 23), rng.randint(0, 59), tzinfo=UTC).isoformat().replace("+00:00", ".000Z")}])
  return out


def hex_color(rng: random.Random) -> str:
  value = f"{rng.getrandbits(24):06x}"
  return "#" + "".join(c.upper() if rng.random() < 0.3 else c for c in value)


def color_cases(rng: random.Random, n: int) -> list[str]:
  out = [
    "#ffffff", "#000000", "#2563eb", "#2563EB", " #2563EB ", "#000528", "#808080", "#7f7f7f", "#7f8080", "#1a1a1a",
    "#ff0000", "#00ff00", "#0000ff", "#ffff00", "#00ffff", "#ff00ff", "#304D83", "#dc2626", "#020202", "#fefefe",
    "#fff", "2563eb", "#2563eg", "#2563eb0", "", "blue", "#2563eb\n", "\t#2563eb", "#2563eb ", "﻿#2563eb",
    "#2563eb\x85", "#2563eb\x1c", " #2563eb", "#２５６３eb", "＃2563eb",
  ]
  # Grays and near-grays around the achromatic threshold (s < 0.05).
  for v in range(0, 256, 5):
    for dv in (0, 1, 2, 3, 6, 9, 13):
      if v + dv < 256:
        out.append(f"#{v:02x}{v:02x}{v + dv:02x}")
  while len(out) < n:
    out.append(hex_color(rng))
  return out


def hsl_cases(rng: random.Random, n: int) -> list[list[float]]:
  out: list[list[float]] = []
  for h in (0.0, 59.999, 60.0, 119.5, 120.0, 180.0, 240.0, 299.9, 300.0, 359.999, 360.0, 720.0, -30.0):
    for s in (0.0, 0.05, 0.3, 0.35, 1.0):
      for lightness in (0.0, 0.15, 0.17, 0.5, 0.62, 1.0):
        out.append([h, s, lightness])
  while len(out) < n:
    pick = rng.random()
    if pick < 0.7:
      out.append([rng.uniform(0, 360), rng.random(), rng.random()])
    elif pick < 0.9:
      # The tones the chrome derivation and the dark lift actually produce.
      out.append([rng.uniform(0, 360), rng.choice([rng.uniform(0, 0.05), rng.uniform(0.3, 0.35), rng.random()]), rng.choice([0.15, 0.16, 0.17, 0.62, rng.uniform(0.15, 0.17)])])
    else:
      out.append([float(rng.randint(0, 359)), rng.randint(0, 100) / 100, rng.randint(0, 100) / 100])
  return out


def brand_cases(rng: random.Random, n: int) -> list[list[object]]:
  out: list[list[object]] = [
    [{"brandColor": "#2563eb"}], [{"brandColor": "#2563eb", "chromeColor": None}], [{"brandColor": "#2563eb", "chromeColor": "#101010"}],
    [{"brandColor": "#ffff00"}], [{"brandColor": "nope"}], [{"brandColor": "#2563eb", "chromeColor": "bad"}], [{"brandColor": "#000528"}],
    [{"brandColor": " #1D4ED8 "}], [{"brandColor": "#000000"}], [{"brandColor": "#767676"}], [{"brandColor": "#777777"}],
  ]
  while len(out) < n:
    # Dark brand colors mostly, so the accessibility gate lets most through.
    r, g, b = (rng.randint(0, rng.choice([120, 160, 255])) for _ in range(3))
    brand = "#" + "".join(f"{c:02x}" for c in (r, g, b))
    pick = rng.random()
    if pick < 0.5:
      out.append([{"brandColor": brand}])
    elif pick < 0.6:
      out.append([{"brandColor": brand, "chromeColor": None}])
    else:
      out.append([{"brandColor": brand, "chromeColor": hex_color(rng)}])
  return out


def record(module: str, export: str, cases: list[list[object]], out: Path, tmp: Path) -> None:
  inputs = tmp / f"{out.name}.cases.json"
  inputs.write_text(json.dumps({"cases": [{"args": [encode(a) for a in args]} for args in cases]}))
  # resolve.ts imports the Supabase service client; it only reads these when called, as the Accounted tests set them.
  env = {**os.environ, "NEXT_PUBLIC_SUPABASE_URL": "http://localhost:54321", "NEXT_PUBLIC_SUPABASE_ANON_KEY": "test-anon-key"}
  subprocess.run(["node", str(RUN), module, export, str(inputs), "--out", str(out)], check=True, env=env)


def main() -> None:
  rng = random.Random(SEED)
  TENANCY.mkdir(exist_ok=True)
  kpi = "src/lib/byra/kpi-aggregate.ts"
  with tempfile.TemporaryDirectory() as tmp:
    t = Path(tmp)
    record(kpi, "sumBuckets", sum_bucket_cases(rng, 10_000), TENANCY / "kpi_sum_buckets.expected.json.gz", t)
    record(kpi, "resultMargin", margin_cases(rng, 10_000), TENANCY / "kpi_result_margin.expected.json.gz", t)
    record(kpi, "mergeMonthlySeries", merge_cases(rng, 3_000), TENANCY / "kpi_merge_monthly_series.expected.json.gz", t)
    record(kpi, "resolvePeriodPreset", preset_cases(rng, 5_000), TENANCY / "kpi_resolve_period_preset.expected.json.gz", t)
    colors = color_cases(rng, 20_000)
    record("src/lib/branding/brand-style.ts", "hexToHslTriplet", [[c] for c in colors] + [[123], [None]], TENANCY / "hex_to_hsl_triplet.expected.json.gz", t)
    record("src/lib/branding/resolve.ts", "deriveChromeColor", [[c] for c in colors], TENANCY / "derive_chrome_color.expected.json.gz", t)
    record("src/lib/branding/resolve.ts", "hslToHex", hsl_cases(rng, 20_000), TENANCY / "hsl_to_hex.expected.json.gz", t)
    record("src/lib/branding/brand-style.ts", "buildBrandVarsCss", brand_cases(rng, 5_000), TENANCY / "build_brand_vars_css.expected.json.gz", t)


if __name__ == "__main__":
  main()
