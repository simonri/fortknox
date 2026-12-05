"""Port of src/lib/extensions/__tests__/completion-log.test.ts."""

from api.integrations.completion_log import CompletionLogNote, note_completion_log, read_completion_log, should_write_completion_log
from starlette.requests import Request


def make_request(path: str = "/a") -> Request:
  return Request({"type": "http", "method": "GET", "scheme": "https", "server": ("x.test", 443), "path": path, "headers": []})


class TestCompletionLogNotes:
  def test_is_empty_for_a_request_nobody_noted(self) -> None:
    assert read_completion_log(make_request()) is None

  def test_merges_fields_across_notes_and_keeps_quiet_once_set(self) -> None:
    request = make_request()
    note_completion_log(request, CompletionLogNote(fields={"mcpMethod": "tools/list", "tool": None}))
    note_completion_log(request, CompletionLogNote(fields={"apiKeyId": "k1"}, quiet=True))
    note_completion_log(request, CompletionLogNote(fields={"tool": "t"}))
    assert read_completion_log(request) == CompletionLogNote(
      fields={"mcpMethod": "tools/list", "tool": "t", "apiKeyId": "k1"},
      quiet=True,
    )

  def test_keeps_notes_per_request_object(self) -> None:
    a = make_request()
    b = make_request()
    note_completion_log(a, CompletionLogNote(quiet=True))
    assert read_completion_log(b) is None


class TestShouldWriteCompletionLog:
  def test_writes_every_call_nobody_marked_quiet_whatever_the_status(self) -> None:
    assert should_write_completion_log(None, 200) is True
    assert should_write_completion_log(CompletionLogNote(fields={"tool": "t"}), 401) is True

  def test_drops_a_quiet_call_unless_it_failed_with_a_5xx(self) -> None:
    assert should_write_completion_log(CompletionLogNote(quiet=True), 202) is False
    assert should_write_completion_log(CompletionLogNote(quiet=True), 405) is False
    assert should_write_completion_log(CompletionLogNote(quiet=True), 500) is True
    assert should_write_completion_log(CompletionLogNote(quiet=False), 200) is True
