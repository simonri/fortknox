"""Port of src/lib/modules/__tests__/resolve.test.ts at the f55bc8614 pin (13 cases, 13 ported). TS `undefined` is
None."""

from api.companies.modules.resolve import get_module, module_for_lib_path, module_for_operation_id, module_for_v1_path, modules_in_dependency_order


class TestGetModule:
  def test_returns_the_definition_for_a_known_id_and_none_otherwise(self) -> None:
    ledger = get_module("ledger")
    invoicing = get_module("invoicing")
    assert ledger is not None and ledger.kind == "kernel"
    assert invoicing is not None and invoicing.kind == "block"
    assert get_module("no-such-module") is None


class TestModuleForOperationId:
  def test_resolves_by_the_prefix_before_the_first_dot(self) -> None:
    assert module_for_operation_id("journal-entries.correct-metadata") == "ledger"
    assert module_for_operation_id("invoices.send-peppol") == "invoicing"
    assert module_for_operation_id("supplier-invoices.attest-policy.get") == "supplier-invoices"
    assert module_for_operation_id("collections.cases.open") == "collections"
    assert module_for_operation_id("arsredovisning.validate-ixbrl") == "year-end"

  def test_answers_none_for_an_unclaimed_prefix_or_a_malformed_id(self) -> None:
    assert module_for_operation_id("nothing.here") is None
    assert module_for_operation_id("invoices") is None
    assert module_for_operation_id(".invoices") is None
    assert module_for_operation_id("") is None


class TestModuleForV1Path:
  def test_resolves_a_company_scoped_pattern_by_its_first_segment(self) -> None:
    assert module_for_v1_path("/api/v1/companies/:companyId/invoices/:id/credit") == "invoicing"
    assert module_for_v1_path("/api/v1/companies/:companyId/journal-entries") == "ledger"
    assert module_for_v1_path("/api/v1/companies/:companyId/bank-feed/banks/:bic") == "bank-feed"

  def test_accepts_the_openapi_spelling_and_a_concrete_request_path_with_a_query_string(self) -> None:
    assert module_for_v1_path("/api/v1/companies/{companyId}/salary-runs/{id}") == "payroll"
    assert module_for_v1_path("/api/v1/companies/3f2a/supplier-invoices/9b?dry_run=true") == "supplier-invoices"

  def test_resolves_routes_outside_a_company_by_their_first_segment_including_the_company_list_itself(self) -> None:
    assert module_for_v1_path("/api/v1/health") == "platform"
    assert module_for_v1_path("/api/v1/companies") == "platform"
    assert module_for_v1_path("/api/v1/operations/:id") == "platform"

  def test_lets_a_longer_claim_carve_a_sub_path_out_of_another_module_segment(self) -> None:
    assert module_for_v1_path("/api/v1/companies/:companyId/fiscal-periods/:id") == "ledger"
    assert module_for_v1_path("/api/v1/companies/:companyId/fiscal-periods/:id/lock") == "ledger"
    assert module_for_v1_path("/api/v1/companies/:companyId/fiscal-periods/:id/arsredovisning/pdf") == "year-end"
    assert module_for_v1_path("/api/v1/companies/c1/fiscal-periods/p1/arsredovisning/signatures/s1") == "year-end"

  def test_answers_none_outside_api_v1_or_for_an_unclaimed_segment(self) -> None:
    assert module_for_v1_path("/api/invoices") is None
    assert module_for_v1_path("/api/v1/") is None
    assert module_for_v1_path("/api/v1/companies/:companyId/no-such-resource") is None


class TestModuleForLibPath:
  def test_accepts_every_spelling_of_a_src_lib_path(self) -> None:
    assert module_for_lib_path("src/lib/invoices/book-service.ts") == "invoicing"
    assert module_for_lib_path("/repo/src/lib/salary/book-run.ts") == "payroll"
    assert module_for_lib_path("@/lib/bookkeeping/engine") == "ledger"
    assert module_for_lib_path("lib/vat/gross-split") == "vat"
    assert module_for_lib_path("collections/forward-hook") == "collections"
    assert module_for_lib_path("C:\\repo\\src\\lib\\pos-sales\\book-day.ts") == "pos"

  def test_lets_a_sub_folder_claim_win_over_its_parent_folder(self) -> None:
    assert module_for_lib_path("bokslut/assets/asset-service.ts") == "assets"
    assert module_for_lib_path("bokslut/assets") == "assets"
    assert module_for_lib_path("bokslut/arsredovisning/build-data.ts") == "year-end"
    assert module_for_lib_path("documents/read/pdf.ts") == "inbox"
    assert module_for_lib_path("documents/link-document.ts") == "ledger"

  def test_does_not_let_a_folder_claim_match_a_sibling_that_merely_shares_its_prefix(self) -> None:
    # `agent` must not swallow `agent-skills`, nor `bokslut/assets` a file named `bokslut/assets-x`.
    assert module_for_lib_path("agent-skills/catalog.ts") == "agent"
    assert module_for_lib_path("bokslut/assets-x.ts") == "year-end"

  def test_answers_none_for_infrastructure_root_files_and_paths_outside_src_lib(self) -> None:
    assert module_for_lib_path("supabase/server.ts") is None
    assert module_for_lib_path("src/lib/logger.ts") is None
    assert module_for_lib_path("src/app/api/invoices/route.ts") is None
    assert module_for_lib_path("@/components/ui/button") is None
    assert module_for_lib_path("./relative/path") is None


class TestModulesInDependencyOrder:
  def test_puts_the_kernels_first_and_every_declared_dependency_before_its_dependent(self) -> None:
    order = [m.id for m in modules_in_dependency_order()]
    assert order[:2] == ["platform", "ledger"]
    assert order.index("transactions") < order.index("bank-feed")
    assert order.index("bank-feed") < order.index("payments")
    assert order.index("payroll") < order.index("expenses")
    assert order.index("assets") < order.index("year-end")
