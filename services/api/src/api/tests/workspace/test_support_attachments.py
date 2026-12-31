"""Port of src/lib/support/__tests__/attachments.test.ts for the server's copy of the rules; the web copy runs the whole
suite in apps/web/src/lib/support/attachments.test.ts."""

import re
from pathlib import Path

from api.workspace.support_attachments import (
  SUPPORT_ATTACHMENT_ACCEPT,
  SUPPORT_ATTACHMENT_TYPES,
  SUPPORT_MAX_ATTACHMENT_TOTAL_BYTES,
  SUPPORT_MAX_ATTACHMENT_TOTAL_MB,
  SUPPORT_MAX_ATTACHMENTS,
  is_supported_attachment_type,
  sanitize_attachment_filename,
  support_attachment_filename,
)

WEB_RULES = Path(__file__).parents[6] / "apps/web/src/lib/support/attachments.ts"


class TestSupportAttachments:
  def test_accepts_the_types_a_support_reader_can_open(self) -> None:
    assert is_supported_attachment_type("image/png")
    assert is_supported_attachment_type("IMAGE/JPEG")
    assert is_supported_attachment_type("application/pdf")

  def test_rejects_everything_else_including_a_missing_type(self) -> None:
    assert not is_supported_attachment_type("application/x-sh")
    assert not is_supported_attachment_type("image/heic")
    assert not is_supported_attachment_type(None)
    assert not is_supported_attachment_type("")

  def test_offers_the_same_list_to_the_file_picker(self) -> None:
    assert SUPPORT_ATTACHMENT_ACCEPT == "image/jpeg,image/png,image/webp,application/pdf"

  def test_allows_five_files_with_a_four_megabyte_combined_budget(self) -> None:
    assert SUPPORT_MAX_ATTACHMENTS == 5
    assert SUPPORT_MAX_ATTACHMENT_TOTAL_MB == 4
    assert SUPPORT_MAX_ATTACHMENT_TOTAL_BYTES == 4 * 1024 * 1024

  def test_the_dialog_applies_the_same_rules(self) -> None:
    source = WEB_RULES.read_text()
    types = re.search(r"SUPPORT_ATTACHMENT_TYPES = \[(.*?)\]", source, re.S)
    assert types is not None
    assert tuple(re.findall(r'"([^"]+)"', types[1])) == SUPPORT_ATTACHMENT_TYPES
    assert f"SUPPORT_MAX_ATTACHMENTS = {SUPPORT_MAX_ATTACHMENTS};" in source
    assert f"SUPPORT_MAX_ATTACHMENT_TOTAL_MB = {SUPPORT_MAX_ATTACHMENT_TOTAL_MB};" in source


class TestSanitizeAttachmentFilename:
  def test_keeps_an_ordinary_name(self) -> None:
    assert sanitize_attachment_filename("skarmbild.png") == "skarmbild.png"

  def test_drops_path_segments_from_both_separators(self) -> None:
    assert sanitize_attachment_filename("../../etc/passwd.png") == "passwd.png"
    assert sanitize_attachment_filename("C:\\Users\\emil\\bild.png") == "bild.png"

  def test_strips_control_characters_that_would_break_a_mail_header(self) -> None:
    assert sanitize_attachment_filename("bild\r\n.png") == "bild.png"

  def test_falls_back_when_nothing_usable_is_left(self) -> None:
    assert sanitize_attachment_filename("") == "bilaga"
    assert sanitize_attachment_filename(None) == "bilaga"
    assert sanitize_attachment_filename("\x00") == "bilaga"

  def test_bounds_a_very_long_name_but_keeps_the_extension(self) -> None:
    result = sanitize_attachment_filename(f"{'a' * 300}.png")
    assert result == f"{'a' * 80}-{'a' * 12}.png"

  def test_a_cut_through_an_emoji_still_encodes(self) -> None:
    result = sanitize_attachment_filename(f"a{'😀' * 60}.png")
    assert result.encode()
    assert result.endswith(".png")


class TestSupportAttachmentFilename:
  def test_forces_the_extension_to_agree_with_the_verified_mime_type(self) -> None:
    assert support_attachment_filename("update.exe", "application/pdf") == "update.pdf"
    assert support_attachment_filename("photo.png", "image/jpeg") == "photo.jpg"

  def test_keeps_the_final_filename_within_the_mail_header_bound(self) -> None:
    result = support_attachment_filename("a" * 150, "application/pdf")
    assert len(result) <= 100
    assert result.endswith(".pdf")
