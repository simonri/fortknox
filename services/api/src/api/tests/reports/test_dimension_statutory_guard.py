"""Port of src/lib/reports/__tests__/dimension-statutory-guard.test.ts (its catalog cases are the web's, next to the catalog).

A dimension-filtered statutory output is a WRONG output: a filtered balansräkning does not balance, a filtered momsdeklaration
under-reports, a filtered SIE export is not the company's bokföring. Which reports take the filter is therefore pinned here:
the suite fails when the filter leaks into a statutory report on any door or generator, or when someone widens a list
without touching this file."""

import ast
from collections.abc import Iterator
from importlib import import_module
from pathlib import Path

import api
import pytest

ROOT = Path(api.__file__).parent
PARSER = "parse_dimension_filter_params"

# The routes that parse the filter: exactly the P&L-safe reports. Accounted's list also holds GET /reports/general-ledger/lines
# (reports.api.10) and the v1 income statement, general ledger and monthly breakdown (public_api.api.06), whose bodies disclose
# the partial view; each joins this list when it lands.
FILTERED_ROUTES = {
  "/reports/resultatrapport",
  "/reports/resultatrapport/xlsx",
  "/reports/resultatrapport/pdf",
  "/reports/income-statement",
  "/reports/income-statement/xlsx",
  "/reports/income-statement/pdf",
  "/reports/general-ledger/accounts",
  "/reports/general-ledger/xlsx",
  "/reports/kpi",
  "/reports/monthly-breakdown",
  "/reports/trial-balance/account/{account_number}/sources",
}

# The read operations whose input takes a dimension.
DIMENSION_READ_OPERATIONS = {
  # The P&L side is filtered; the balance-side figures stay company-wide.
  "reports.kpi",
  # dim_no picks the matrix's axis (one column per value); it filters nothing.
  "reports.dimension-pnl",
  # Result accounts only, on both the actuals and the budget lines. Not a statutory report.
  "reports.budget-vs-actual",
  # dim_a and dim_b pick the two axes, code_a and code_b one cell. Result accounts only.
  "reports.dimension-cross",
  "reports.dimension-cross-lines",
}

MCP_FILTER_TOOLS = {
  "gnubok_get_income_statement",
  "gnubok_get_general_ledger",
  # A journal line query, not a report: it filters lines and totals the match.
  "gnubok_query_journal",
  # Not a filterable report, but agents use the filter as a P&L per project: the answer must carry partial_view.
  "gnubok_get_trial_balance",
}

# The statutory generators.
STATUTORY_GENERATORS = (
  "reports/balance_sheet.py",
  "reports/balansrapport.py",
  "reports/kassaflodesanalys.py",
  "reports/vat_declaration.py",
  "reports/sie_export.py",
  "reports/full_archive_export.py",
  "reports/continuity_check.py",
  "reports/periodisk_sammanstallning.py",
  "reports/ink3/engine.py",
  "tax/ink2/engine.py",
  "tax/ne_bilaga/engine.py",
  "annual_report/build_data.py",
  "annual_report/ixbrl/build_input.py",
  "annual_report/ixbrl/k2_mapper.py",
  "closing/bolagsskatt.py",
  "closing/tax_adjustments.py",
  "closing/enskild_firma/declaration_preview.py",
  "closing/dispositions_proposal.py",
  "closing/overavskrivningar.py",
  "bookkeeping/year_end_service.py",
)

FILTERABLE_GENERATORS = {
  "generate_trial_balance",
  "generate_trial_balance_with_year_opening",
  "generate_income_statement",
  "generate_general_ledger",
  "generate_general_ledger_overview",
  "generate_monthly_breakdown",
  "generate_resultatrapport",
  "generate_kpi_report",
}

type Function = ast.FunctionDef | ast.AsyncFunctionDef


def called_name(call: ast.Call) -> str:
  return call.func.attr if isinstance(call.func, ast.Attribute) else call.func.id if isinstance(call.func, ast.Name) else ""


def calls_in(tree: ast.AST) -> list[ast.Call]:
  return [node for node in ast.walk(tree) if isinstance(node, ast.Call)]


def generators_given_dimensions(tree: ast.AST) -> set[str]:
  """The filterable generators the code calls with a dimensions option."""
  return {name for call in calls_in(tree) if (name := called_name(call)) in FILTERABLE_GENERATORS and any(k.arg == "dimensions" for k in call.keywords)}


def filters_lines_on_dimensions(tree: ast.AST) -> bool:
  """A jsonb containment on the lines' bag: `.contains("dimensions", ...)`, or `dimensions @>` in SQL."""
  contains = any(called_name(call) == "contains" and call.args and _text(call.args[0]) == "dimensions" for call in calls_in(tree))
  return contains or any("dimensions @>" in _text(node) for node in ast.walk(tree))


def _text(node: ast.AST) -> str:
  return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else ""


def sources() -> Iterator[tuple[str, ast.Module]]:
  for path in sorted(ROOT.rglob("*.py")):
    relative = path.relative_to(ROOT).as_posix()
    if not relative.startswith("tests/"):
      yield relative, ast.parse(path.read_text())


def functions_of(module: ast.Module) -> dict[str, Function]:
  return {node.name: node for node in module.body if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)}


def with_helpers(function: Function, functions: dict[str, Function]) -> list[Function]:
  """The function and every function of its own module it reaches."""
  seen, queue = {function.name: function}, [function]
  while queue:
    for name in {called_name(call) for call in calls_in(queue.pop())} & functions.keys() - seen.keys():
      seen[name] = functions[name]
      queue.append(functions[name])
  return list(seen.values())


def route_paths(function: Function) -> list[str]:
  """The paths of `@router.get("/...")` and its siblings."""
  decorators = [d for d in function.decorator_list if isinstance(d, ast.Call) and called_name(d) in {"get", "post", "put", "patch", "delete"}]
  return [_text(d.args[0]) for d in decorators if d.args]


@pytest.fixture(scope="module")
def routes() -> dict[str, list[Function]]:
  """Each route with the code of its handler and the helpers beside it."""
  found: dict[str, list[Function]] = {}
  for _, module in sources():
    functions = functions_of(module)
    for function in functions.values():
      for path in route_paths(function):
        found.setdefault(path, []).extend(with_helpers(function, functions))
  # The scan must see the whole API, or the checks below prove nothing.
  assert len(found) > 300
  return found


class TestStatutoryExclusion:
  def test_no_statutory_report_route_parses_the_dimension_filter(self, routes: dict[str, list[Function]]) -> None:
    # Nothing less than the list either: a listed route that drops the filter shows an unfiltered report under a "Filtrerad" chip.
    parsing = {path for path, code in routes.items() if any(called_name(call) == PARSER for f in code for call in calls_in(f))}
    assert parsing == FILTERED_ROUTES

  def test_no_other_route_hands_a_filterable_generator_a_dimensions_option(self, routes: dict[str, list[Function]]) -> None:
    assert {path for path, code in routes.items() if any(generators_given_dimensions(f) for f in code)} - FILTERED_ROUTES == set()

  @pytest.mark.needs_stub("agent:src/lib/operations/registry.ts OPERATIONS")
  def test_only_the_listed_read_operations_take_a_dimension_input(self) -> None:
    operations = import_module("api.operations.registry").OPERATIONS
    takes = {o.id for o in operations if o.kind == "read" and any(name.startswith(("dim_", "dimension")) for name in o.input.model_fields)}
    assert takes == DIMENSION_READ_OPERATIONS

  @pytest.mark.needs_stub("mcp:src/extensions/general/mcp-server/server.ts report tools")
  def test_only_the_listed_mcp_tools_apply_a_dimension_filter_and_the_trial_balance_discloses_it(self) -> None:
    tools: dict[str, list[Function]] = {}
    for path, module in sources():
      if path.startswith("mcp/tools/"):
        functions = functions_of(module)
        tools |= {name: with_helpers(f, functions) for name, f in functions.items() if name.startswith("gnubok_")}
    assert len(tools) > 150
    filtering = {name for name, code in tools.items() if any(generators_given_dimensions(f) or filters_lines_on_dimensions(f) for f in code)}
    assert filtering == MCP_FILTER_TOOLS
    disclosed = [call for f in tools["gnubok_get_trial_balance"] for call in calls_in(f) if called_name(call) == "dimension_filter_partial_view"]
    assert any(k.arg == "balance_check" and getattr(k.value, "value", None) is True for call in disclosed for k in call.keywords)

  @pytest.mark.parametrize("path", STATUTORY_GENERATORS)
  def test_a_statutory_generator_never_filters_on_line_dimensions(self, path: str) -> None:
    tree = ast.parse((ROOT / path).read_text())
    assert not filters_lines_on_dimensions(tree)
    doors = [f.args for name, f in functions_of(tree).items() if not name.startswith("_")]
    parameters = {arg.arg for args in doors for arg in (*args.posonlyargs, *args.args, *args.kwonlyargs)}
    assert not parameters & {"dimensions", "dimension_filter"}
    assert "api.reports.dimension_filter" not in {node.module for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)}

  @pytest.mark.parametrize("path", STATUTORY_GENERATORS)
  def test_a_statutory_generator_hands_no_filterable_generator_dimensions(self, path: str) -> None:
    # They may call the P&L generators (the kassaflödesanalys reads the trial balance), never with a dimensions option.
    assert generators_given_dimensions(ast.parse((ROOT / path).read_text())) == set()

  def test_the_scanner_sees_the_option_deep_inside_a_long_call_and_not_a_declaration(self) -> None:
    call = "r = await generate_income_statement(session, c, p, from_date=a, closing_entry=fn(a, b), dimensions={'6': 'P1'})"
    assert generators_given_dimensions(ast.parse(call)) == {"generate_income_statement"}
    assert generators_given_dimensions(ast.parse("async def generate_trial_balance(session, dimensions=None): ...")) == set()
    assert filters_lines_on_dimensions(ast.parse("q.contains('dimensions', bag)"))
    assert filters_lines_on_dimensions(ast.parse("text(f'AND l.dimensions @> CAST(:d AS jsonb) {more}')"))
