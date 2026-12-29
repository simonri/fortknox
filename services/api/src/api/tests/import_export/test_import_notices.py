"""An import's notices, by severity and code (port of src/lib/import/__tests__/notices.test.ts)."""

from api.sie.notices import group_notices, legacy_notices, make_notice, notices_from_parse_issues, resolve_notices, sort_notices


class TestImportNotices:
  def test_groups_by_tier_and_keeps_emission_order_inside_a_tier(self) -> None:
    groups = group_notices([make_notice("a", "info"), make_notice("b", "action"), make_notice("c", "notice"), make_notice("d", "action")])
    assert [n["code"] for n in groups["actions"]] == ["b", "d"]
    assert [n["code"] for n in groups["notices"]] == ["c"]
    assert [n["code"] for n in groups["infos"]] == ["a"]

  def test_sorts_actions_first_then_notices_then_info_stably(self) -> None:
    ordered = sort_notices([make_notice("i1", "info"), make_notice("n1", "notice"), make_notice("a1", "action"), make_notice("n2", "notice")])
    assert [n["code"] for n in ordered] == ["a1", "n1", "n2", "i1"]

  def test_wraps_free_text_warnings_as_legacy_notices_in_the_notice_tier(self) -> None:
    assert legacy_notices(["x", "y"]) == [
      {"code": "legacy", "severity": "notice", "params": {"text": "x"}},
      {"code": "legacy", "severity": "notice", "params": {"text": "y"}},
    ]
    assert legacy_notices(None) == []

  def test_maps_parser_issues_onto_the_tiers_and_drops_errors(self) -> None:
    out = notices_from_parse_issues(
      [
        {"row": 3, "message": "Ogiltigt datum", "severity": "warning"},
        {"row": 0, "message": "Decimalavgränsare ser fel ut", "severity": "warning"},
        {"line": 12, "message": "Okänd tagg", "severity": "info"},
        {"row": 5, "message": "Blockerande", "severity": "error"},
      ]
    )
    assert out == [
      {"code": "parse_issue_row", "severity": "notice", "params": {"row": 3, "message": "Ogiltigt datum"}},
      {"code": "parse_issue", "severity": "notice", "params": {"message": "Decimalavgränsare ser fel ut"}},
      {"code": "parse_issue_row", "severity": "info", "params": {"row": 12, "message": "Okänd tagg"}},
    ]

  def test_prefers_the_structured_list_and_falls_back_to_legacy_strings(self) -> None:
    structured = resolve_notices(
      {
        "notices": [make_notice("sie_ib_rounding", "info"), make_notice("sie_ib_unbalanced", "action")],
        "warnings": ["ignored when notices exist"],
      }
    )
    assert [n["code"] for n in structured] == ["sie_ib_unbalanced", "sie_ib_rounding"]

    legacy = resolve_notices({"warnings": ["369 konton bytte namn"]})
    assert legacy == [{"code": "legacy", "severity": "notice", "params": {"text": "369 konton bytte namn"}}]

    # A producer that emits notices decides what is shown: a string it left unwrapped (rendered by a dedicated card)
    # must not resurface.
    assert resolve_notices({"notices": [], "warnings": ["Resultatet har inte förts om"]}) == []

  def test_excludes_codes_a_dedicated_card_already_renders_by_code_and_never_by_text(self) -> None:
    out = resolve_notices(
      {
        "notices": [
          make_notice("sie_vouchers_skipped", "action", {"count": 3, "parts": "3 tomma"}),
          make_notice("legacy", "notice", {"text": "3 verifikationer hoppades över"}),
        ]
      },
      ["sie_vouchers_skipped"],
    )
    assert [n["code"] for n in out] == ["legacy"]
