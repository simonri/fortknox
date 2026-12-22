"""Ports of the pure vendor-logo tests:

- src/lib/vendor-logos/__tests__/domain.test.ts
- src/lib/vendor-logos/__tests__/excluded.test.ts
- src/lib/vendor-logos/__tests__/html-robots.test.ts
- src/lib/vendor-logos/__tests__/resolve.test.ts
- src/lib/vendor-logos/__tests__/image.test.ts
"""

import io
import re
import struct
import time

import pytest
from api.parties.vendor_logos.aliases import VENDOR_KEY_DOMAINS, curated_domains, merchant_alias_domain
from api.parties.vendor_logos.collect import static_domains
from api.parties.vendor_logos.domain import email_domain, hosts_in_text, main_label, registrable_domain
from api.parties.vendor_logos.excluded import is_excluded_domain
from api.parties.vendor_logos.html import IconLink, icon_links, largest_declared_size, resolve_url
from api.parties.vendor_logos.image import NormalisedIcon, is_safe_svg, normalise_icon, sniff_format
from api.parties.vendor_logos.resolve import ResolvedDomain, domain_matches_name, resolve_vendor_domain
from api.parties.vendor_logos.robots import ALLOW_ALL, parse_robots, pattern_matches, robots_allows
from api.parties.vendor_marks import VENDOR_KEYS
from PIL import Image

# fmt: off
EXCLUDED = [
  "skatteverket.se", "www.skatteverket.se", "nordea.se", "handelsbanken.se", "swedbank.se", "seb.se", "sebgroup.com",
  "danskebank.se", "lansforsakringar.se", "lf.se", "avanza.se", "icabanken.se", "sparbankensyd.se", "revolut.com",
  "wise.com", "klarna.com", "paypal.com", "stripe.com", "svea.com", "lunar.app", "gmail.com", "googlemail.com",
  "hotmail.com", "hotmail.se", "outlook.com", "outlook.se", "live.se", "icloud.com", "me.com", "yahoo.com",
  "yahoo.se", "telia.com", "bredband.net", "spray.se", "comhem.se", "proton.me", "billogram.com", "billogram.se",
  "fortnox.se", "visma.se", "visma.com", "kivra.com", "kivra.se", "mailgun.org", "sendgrid.net", "amazonses.com",
  "pagero.com", "inexchange.se", "peppol.eu",
]
# fmt: on


class TestRegistrableDomain:
  def test_keys_the_registrable_domain_lower_case_without_www_or_a_subdomain(self) -> None:
    assert registrable_domain("WWW.Telia.SE") == "telia.se"
    assert registrable_domain("pending.uber.com") == "uber.com"
    assert registrable_domain("cloud.google.com") == "google.com"
    assert registrable_domain("shop.bbc.co.uk") == "bbc.co.uk"
    assert registrable_domain("x.ai") == "x.ai"

  @pytest.mark.parametrize("host", ["localhost", "10.0.0.1", "[::1]", "bad_label.se", "example.123", "", None])
  def test_refuses_what_is_not_a_public_host(self, host: str | None) -> None:
    assert registrable_domain(host) is None

  def test_with_common_tlds_only_refuses_an_uncommon_tld(self) -> None:
    assert registrable_domain("example.museum", common_tlds_only=True) is None
    assert registrable_domain("example.se", common_tlds_only=True) == "example.se"

  def test_main_label_is_the_label_the_brand_is_named_by(self) -> None:
    assert main_label("telia.se") == "telia"
    assert main_label("bbc.co.uk") == "bbc"


class TestHostsInText:
  @pytest.mark.parametrize(
    ("text", "hosts"),
    [
      ("APPLE.COM/BILL", ["apple.com"]),
      ("inet.se", ["inet.se"]),
      ("ELEVENLABS.IO", ["elevenlabs.io"]),
      ("www.cinode.com", ["cinode.com"]),
      ("shipmondo.com se", ["shipmondo.com"]),
      ("UBR* PENDING.UBER.COM", ["uber.com"]),
      ("SVEA*EDEKLARERA.SE", ["edeklarera.se"]),
    ],
  )
  def test_reads_a_host(self, text: str, hosts: list[str]) -> None:
    assert hosts_in_text(text) == hosts

  @pytest.mark.parametrize("text", ["faktura@telia.se", "Card transaction of 12.50 EUR", "APPLE.COMBILL", "HALLON AB.SE", "3.se", "example.museum", None])
  def test_ignores_mail_addresses_amounts_broken_hosts_and_legal_forms(self, text: str | None) -> None:
    assert hosts_in_text(text) == []


class TestEmailDomain:
  def test_reads_a_bare_address_and_a_header_value(self) -> None:
    assert email_domain("faktura@telia.se") == "telia.se"
    assert email_domain("Telia <noreply@notify.telia.se>") == "telia.se"
    assert email_domain('"Loopia AB" <info@loopia.se>') == "loopia.se"

  def test_is_none_without_an_address(self) -> None:
    assert email_domain("Telia") is None
    assert email_domain(None) is None


class TestIsExcludedDomain:
  @pytest.mark.parametrize("domain", EXCLUDED)
  def test_never_fetches(self, domain: str) -> None:
    assert is_excluded_domain(domain) is True

  @pytest.mark.parametrize("domain", ["telia.se", "tele2.se", "loopia.se", "hallon.se", "bokio.se", "linear.app", "systembolaget.se", "sl.se", "x.ai"])
  def test_fetches_the_brand_site(self, domain: str) -> None:
    assert is_excluded_domain(domain) is False

  @pytest.mark.parametrize("domain", ["localhost", "127.0.0.1", ""])
  def test_treats_an_unparseable_host_as_excluded(self, domain: str) -> None:
    assert is_excluded_domain(domain) is True


PAGE = """<!doctype html><html><head>
    <link rel="icon" href="/favicon.ico" sizes="16x16 32x32">
    <link rel="mask-icon" href="/pinned.svg" color="#000">
    <link rel='apple-touch-icon' sizes='180x180' href='/apple-180.png'>
    <link href="https://cdn.example.com/icon.svg" rel="icon" type="image/svg+xml">
    <link rel="shortcut icon" href="//cdn.example.com/big.png?v=1&amp;x=2" sizes="192x192">
    <link rel="stylesheet" href="/site.css">
  </head><body><link rel="icon" href="/body-icon.png"></body></html>"""


class TestIconLinks:
  def test_reads_touch_icons_svg_icons_and_other_icons_from_the_head_resolved_against_the_page(self) -> None:
    assert icon_links(PAGE, "https://www.example.com/sv/") == [
      IconLink("icon", "https://www.example.com/favicon.ico", 32),
      IconLink("apple-touch-icon", "https://www.example.com/apple-180.png", 180),
      IconLink("svg-icon", "https://cdn.example.com/icon.svg", None),
      IconLink("icon", "https://cdn.example.com/big.png?v=1&x=2", 192),
    ]

  def test_honours_base_href(self) -> None:
    html = '<head><base href="https://static.example.com/assets/"><link rel="apple-touch-icon" href="touch.png"></head>'
    assert icon_links(html, "https://example.com/")[0].url == "https://static.example.com/assets/touch.png"

  def test_decodes_an_apostrophe_reference_that_the_decimal_pass_wrote(self) -> None:
    html = '<head><link rel="icon" href="&#38;#39;a.png"></head>'
    assert icon_links(html, "https://ex.se/")[0].url == "https://ex.se/'a.png"

  def test_drops_hrefs_that_are_not_web_or_data_urls(self) -> None:
    html = '<head><link rel="icon" href="javascript:alert(1)"><link rel="icon" href="file:///etc/passwd"></head>'
    assert icon_links(html, "https://example.com/") == []

  def test_reads_the_largest_declared_size(self) -> None:
    assert largest_declared_size("16x16 180x180 32x32") == 180
    assert largest_declared_size("any") is None
    assert largest_declared_size(None) is None

  @pytest.mark.parametrize(
    ("href", "url"),
    [
      ("a.png", "https://e.se/a/b/a.png"),
      ("../x/./y.png", "https://e.se/a/x/y.png"),
      ("?q=1", "https://e.se/a/b/c.html?q=1"),
      ("https:rel.png", "https://e.se/a/b/rel.png"),
      ("\\\\c.se\\a", "https://c.se/a"),
      ("\n/tr\tim ", "https://e.se/trim"),
      ("https://", None),
    ],
  )
  def test_resolves_an_href_as_new_url_does(self, href: str, url: str | None) -> None:
    # The answers are Node's new URL(href, base).
    assert resolve_url(href, "https://e.se/a/b/c.html?q=/1#/f") == url


class TestRobots:
  def test_uses_our_own_group_when_there_is_one_else_the_star(self) -> None:
    own = parse_robots("User-agent: *\nDisallow: /\n\nUser-agent: FortknoxLogoFetcher\nAllow: /\n")
    assert robots_allows(own, "/apple-touch-icon.png") is True
    star = parse_robots("User-agent: Googlebot\nAllow: /\n\nUser-agent: *\nDisallow: /\n")
    assert robots_allows(star, "/") is False

  def test_lets_the_longest_rule_win_allow_on_a_tie_with_star_and_dollar(self) -> None:
    rules = parse_robots("User-agent: *\nDisallow: /private\nAllow: /private/icons\nDisallow: /*.json$\nDisallow:\n")
    assert robots_allows(rules, "/private/x") is False
    assert robots_allows(rules, "/private/icons/a.png") is True
    assert robots_allows(rules, "/data.json") is False
    assert robots_allows(rules, "/data.json?x") is True
    assert robots_allows(rules, "/") is True
    assert robots_allows(parse_robots("User-agent: *\nDisallow: /a\nAllow: /a\n"), "/a") is True

  def test_shares_a_group_between_consecutive_user_agent_lines(self) -> None:
    rules = parse_robots("User-agent: foo\nUser-agent: fortknoxlogofetcher\nDisallow: /favicon\n")
    assert robots_allows(rules, "/favicon.ico") is False
    assert robots_allows(rules, "/") is True

  def test_allows_everything_without_rules(self) -> None:
    assert robots_allows(ALLOW_ALL, "/anything") is True

  def test_matches_wildcards_without_exponential_backtracking(self) -> None:
    started = time.monotonic()
    assert pattern_matches(f"/{'*a' * 40}b", f"/{'a' * 200}") is False
    assert time.monotonic() - started < 0.5
    assert pattern_matches("/a*b$", "/axxb") is True
    assert pattern_matches("/a*b$", "/axxbc") is False

  def test_reads_a_comment_and_a_version_to_the_end_of_the_line_past_a_line_separator(self) -> None:
    # RFC 9309 ends lines at CR and LF only.
    commented = parse_robots("User-agent: *\nDisallow: /private # note\u2028more\n")
    assert robots_allows(commented, "/private/x") is False
    assert robots_allows(commented, "/") is True
    own = parse_robots("User-agent: *\nDisallow: /\n\nUser-agent: FortknoxLogoFetcher/1.0\u2028x\nAllow: /\n")
    assert robots_allows(own, "/apple-touch-icon.png") is True

  def test_reads_long_runs_of_hashes_and_slashes_at_once(self) -> None:
    started = time.monotonic()
    for n in (60_000, 200_000):
      rules = parse_robots(f"User-agent: somebot/{'/' * n}\u2028x\nDisallow: /\n\nUser-agent: *\nDisallow: /a{'#' * n}\u2028x\n")
      assert time.monotonic() - started < 1
      assert robots_allows(rules, "/b") is True


class TestResolveVendorDomain:
  def test_a_reads_a_host_written_in_the_text_first(self) -> None:
    assert resolve_vendor_domain("APPLE.COM/BILL") == ResolvedDomain("apple.com", "text")
    assert resolve_vendor_domain("www.cinode.com") == ResolvedDomain("cinode.com", "text")
    assert resolve_vendor_domain("shipmondo.com se") == ResolvedDomain("shipmondo.com", "text")
    assert resolve_vendor_domain("Kortköp", texts=["ELEVENLABS.IO"]) == ResolvedDomain("elevenlabs.io", "text")

  def test_a_reads_a_host_the_directory_seed_names_outright_as_the_seed_says(self) -> None:
    assert resolve_vendor_domain("MSBILL.INFO") == ResolvedDomain("microsoft.com", "text")

  def test_reads_behind_a_payment_processor_and_nothing_when_the_merchant_is_unknown(self) -> None:
    assert resolve_vendor_domain("PADDLE.NET* FASTMAIL") == ResolvedDomain("fastmail.com", "alias")
    assert resolve_vendor_domain("SVEA*EDEKLARERA.SE") == ResolvedDomain("edeklarera.se", "text")
    assert resolve_vendor_domain("MOL*RINKEL B V") is None

  def test_b_takes_the_directory_seed_logo_domain(self) -> None:
    assert resolve_vendor_domain("LOOPIA AB") == ResolvedDomain("loopia.se", "directory")
    assert resolve_vendor_domain("Systembolaget") == ResolvedDomain("systembolaget.se", "directory")

  def test_c_takes_the_curated_aliases(self) -> None:
    assert resolve_vendor_domain("Hallon") == ResolvedDomain("hallon.se", "alias")
    assert resolve_vendor_domain("hallon / billogram") == ResolvedDomain("hallon.se", "alias")
    assert resolve_vendor_domain("LINEAR SOFTWARE INC") == ResolvedDomain("linear.app", "alias")
    assert resolve_vendor_domain("GROK XAI") == ResolvedDomain("x.ai", "alias")

  def test_never_answers_an_excluded_domain_at_any_step(self) -> None:
    for name in ("Skatteverket", "SKATTEVERKET.SE", "Fortnox Finans AB", "Klarna Bank AB", "avgifter nordea"):
      assert resolve_vendor_domain(name) is None, name
    assert resolve_vendor_domain("Hallon", emails=["noreply@billogram.com"]) == ResolvedDomain("hallon.se", "alias")

  def test_d_takes_a_mail_domain_only_when_its_label_is_the_counterpart_name(self) -> None:
    assert resolve_vendor_domain("Acme Konsult AB", emails=["faktura@acme.se"]) == ResolvedDomain("acme.se", "email")
    assert resolve_vendor_domain("Byrå Ett AB", emails=["Billogram <noreply@billogram.com>"]) is None
    assert resolve_vendor_domain("Acme Konsult AB", emails=["kalle@gmail.com"]) is None
    assert resolve_vendor_domain("Acme Konsult AB", emails=["ekonomi@minfirma.se"]) is None

  @pytest.mark.parametrize("name", ["Acme Konsult AB", "Kalle Andersson", None])
  def test_never_guesses_a_domain_from_a_name_alone(self, name: str | None) -> None:
    assert resolve_vendor_domain(name) is None


class TestDomainMatchesName:
  def test_matches_a_word_of_the_name_or_words_run_together(self) -> None:
    assert domain_matches_name("telia.se", "Telia Sverige AB") is True
    assert domain_matches_name("clasohlson.com", "Clas Ohlson AB") is True
    assert domain_matches_name("kjell-och-company.se", "Kjell och Company") is True

  def test_never_matches_on_a_legal_form_or_a_generic_word(self) -> None:
    assert domain_matches_name("ab.se", "Hallon AB") is False
    assert domain_matches_name("sverige.se", "Telia Sverige AB") is False
    assert domain_matches_name("billogram.com", "Hallon") is False


class TestCuratedDomains:
  def test_names_a_domain_or_none_for_every_vendor_key_the_marks_know(self) -> None:
    assert sorted(VENDOR_KEY_DOMAINS) == sorted(VENDOR_KEYS)

  def test_lists_only_registrable_fetchable_domains(self) -> None:
    for domain in (*curated_domains(), *static_domains()):
      assert registrable_domain(domain) == domain
      assert is_excluded_domain(domain) is False, domain

  def test_matches_merchant_aliases_the_vendor_marks_way_short_words_only_first(self) -> None:
    assert merchant_alias_domain("XAI GROK") == "x.ai"
    assert merchant_alias_domain("Betalning till xai") is None
    assert merchant_alias_domain("Ingram Micro Luxembourg Sarl") == "ingrammicro.com"


def encoded(image: Image.Image, fmt: str = "PNG") -> bytes:
  out = io.BytesIO()
  image.save(out, format=fmt)
  return out.getvalue()


def png(size: int, *, transparent: bool = False) -> bytes:
  if not transparent:
    return encoded(Image.new("RGBA", (size, size), (20, 90, 200, 255)))
  # A small dot in the middle of a transparent square: a glyph, not a tile.
  image = Image.new("RGBA", (size, size), (0, 0, 0, 0))
  dot = round(size / 3)
  image.paste((238, 17, 17, 255), ((size - dot) // 2, (size - dot) // 2, (size + dot) // 2, (size + dot) // 2))
  return encoded(image)


def ico(*entries: tuple[int, bytes]) -> bytes:
  """An ICO file holding the given entries (PNG bytes or raw 32-bit BMP DIBs)."""
  header, offset = struct.pack("<HHH", 0, 1, len(entries)), 6 + 16 * len(entries)
  for size, data in entries:
    header += struct.pack("<BBBBHHII", size % 256, size % 256, 0, 0, 1, 32, len(data), offset)
    offset += len(data)
  return header + b"".join(data for _, data in entries)


def bmp32(size: int, *, top: bytes = b"\xc8\x64\x0a\xff") -> bytes:
  """BGRA rows, bottom-up, the topmost row in `top`."""
  header = struct.pack("<IiiHHIIiiII", 40, size, size * 2, 1, 32, 0, 0, 0, 0, 0, 0)
  return header + b"\xc8\x64\x0a\xff" * (size * (size - 1)) + top * size + bytes(-(-size // 32) * 4 * size)


SVG = '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24"><circle cx="12" cy="12" r="10" fill="#0a7"/></svg>'

ILLUSTRATOR_DOCTYPE = f"""<?xml version="1.0" encoding="utf-8"?>
<!-- Generator: Adobe Illustrator 15.0.0, SVG Export Plug-In  -->
<!DOCTYPE svg PUBLIC "-//W3C//DTD SVG 1.1//EN" "http://www.w3.org/Graphics/SVG/1.1/DTD/svg11.dtd">
{SVG}"""


class TestSniffFormat:
  def test_reads_the_format_from_the_bytes(self) -> None:
    assert sniff_format(png(100)) == "png"
    assert sniff_format(SVG.encode()) == "svg"
    assert sniff_format(f'<?xml version="1.0"?>\n{SVG}'.encode()) == "svg"
    assert sniff_format(ico((32, png(32)))) == "ico"
    assert sniff_format(b"<html><body>not an icon</body></html>") is None

  @pytest.mark.parametrize(
    "head",
    [
      f'<?xml version="1.0" encoding="utf-8"?>\n<!-- Generator: Adobe Illustrator 24.0.0, SVG Export Plug-In . SVG Version: 6.00 Build 0)  -->\n{SVG}',
      ILLUSTRATOR_DOCTYPE,
      f'<?xml version="1.0" encoding="UTF-8" standalone="no"?>\n<!-- Created with Inkscape (http://www.inkscape.org/) -->\n\n{SVG}',
      f"<!-- one -->\n<!-- two -->\n{SVG}",
      f"<!-- one --><!DOCTYPE svg><!-- two -->{SVG}",
      f"{'<!---->' * 100}{SVG}",
      '\ufeff\n<SVG xmlns="http://www.w3.org/2000/svg"></SVG>',
    ],
    ids=["illustrator", "illustrator_doctype", "inkscape", "two_comments", "doctype_between_comments", "hundred_comments", "bom_upper_case"],
  )
  def test_reads_a_head_as_svg(self, head: str) -> None:
    assert sniff_format(head.encode()) == "svg"

  @pytest.mark.parametrize("head", [f"<!-- {SVG}", f"<p>logo</p>{SVG}", "<svgx/>"], ids=["open_comment", "text_before", "not_svg"])
  def test_does_not_read_a_head_as_svg(self, head: str) -> None:
    assert sniff_format(head.encode()) is None

  def test_answers_at_once_for_a_head_of_repeated_comment_ends_up_to_the_kilobyte_it_reads(self) -> None:
    started = time.monotonic()
    for n in (18, 22, 26, 30, 200):
      assert sniff_format(f"<!--{'--><!--' * n}x".encode()) is None
      assert time.monotonic() - started < 1


class TestIsSafeSvg:
  def test_refuses_entities_outside_references_foreign_object_and_imports(self) -> None:
    assert is_safe_svg(SVG) is True
    assert is_safe_svg('<svg><use href="#a"/><linearGradient id="a"/><rect fill="url(#a)"/></svg>') is True
    for svg in (
      '<!DOCTYPE svg [<!ENTITY x "y">]><svg>&x;</svg>',
      '<svg><image href="file:///etc/passwd"/></svg>',
      '<svg><image xlink:href="https://tracker.example/p.png"/></svg>',
      "<svg><foreignObject/></svg>",
      '<svg><style>@import "x.css";</style></svg>',
      '<svg><rect style="fill:url(https://x.example/a)"/></svg>',
    ):
      assert is_safe_svg(svg) is False, svg

  def test_reads_a_reference_with_spaces_around_it(self) -> None:
    assert is_safe_svg('<svg><use href=" #a "/></svg>') is True
    assert is_safe_svg("<svg><image xlink:href = ' data:image/png;base64,iVBORw0KGgo='/></svg>") is True
    assert is_safe_svg('<svg><image href="  https://tracker.example/p.png"/></svg>') is False

  def test_answers_at_once_for_a_reference_that_is_never_closed_up_to_an_icon_as_large_as_we_fetch(self) -> None:
    started = time.monotonic()
    for size in (80 * 1024, 300 * 1024):
      assert is_safe_svg('<svg><a href="'.ljust(size)) is True
      assert time.monotonic() - started < 1


def normalised(data: bytes) -> tuple[NormalisedIcon, Image.Image]:
  out = normalise_icon(data)
  assert isinstance(out, NormalisedIcon), out
  image = Image.open(io.BytesIO(out.png))
  assert (image.format, image.mode, image.size) == ("PNG", "RGBA", (128, 128))
  return out, image


class TestNormaliseIcon:
  def test_turns_an_opaque_180_px_tile_into_a_128_px_png_that_fills_the_square(self) -> None:
    out, image = normalised(png(180))
    assert out.width == 180
    assert re.fullmatch(r"[0-9a-f]{64}", out.sha256)
    assert image.getpixel((0, 0)) == (20, 90, 200, 255)

  def test_gives_a_transparent_glyph_a_margin(self) -> None:
    _, image = normalised(png(160, transparent=True))
    assert image.getchannel("A").getpixel((4, 64)) == 0
    assert image.getpixel((64, 64)) == (238, 17, 17, 255)

  def test_refuses_a_source_under_96_px(self) -> None:
    assert normalise_icon(png(64)) == "too_small"

  def test_rasterises_a_safe_svg_and_refuses_an_unsafe_one(self) -> None:
    out, image = normalised(SVG.encode())
    assert out.width is None
    # A glyph with its margin, on transparency: the circle's box is sharp's (21, 21, 107, 107).
    assert image.getchannel("A").getbbox() == (21, 21, 107, 107)
    assert image.getpixel((64, 64)) == (0, 170, 119, 255)
    assert normalise_icon(b'<svg xmlns="http://www.w3.org/2000/svg"><image href="file:///etc/passwd"/></svg>') == "unsafe_svg"

  def test_fills_the_square_with_an_opaque_svg_of_its_own_pixel_size(self) -> None:
    _, image = normalised(b'<svg xmlns="http://www.w3.org/2000/svg" width="100" height="100"><rect width="100" height="100" fill="#c21"/></svg>')
    assert {image.getpixel(xy) for xy in ((0, 0), (127, 0), (0, 127), (127, 127))} == {(204, 34, 17, 255)}

  def test_takes_the_largest_png_entry_of_an_ico_and_refuses_one_with_only_small_entries(self) -> None:
    out, _ = normalised(ico((32, png(32)), (128, png(128))))
    assert out.width == 128
    assert normalise_icon(ico((16, png(16)), (48, png(48)))) == "too_small"

  def test_decodes_a_32_bit_bmp_entry_of_an_ico(self) -> None:
    out, image = normalised(ico((96, bmp32(96, top=b"\x00\x00\xff\xff"))))
    assert out.width == 96
    assert image.getpixel((64, 64)) == (10, 100, 200, 255)
    # Bottom-up rows: the last row of the file is the top of the picture.
    top, bottom = image.getpixel((64, 0)), image.getpixel((64, 127))
    assert isinstance(top, tuple)
    assert top[0] > 200
    assert bottom == (10, 100, 200, 255)

  def test_refuses_what_is_not_an_image_and_a_source_over_the_pixel_budget(self) -> None:
    assert normalise_icon(b"<html></html>") == "unsupported"
    assert normalise_icon(b"\x89PNG\r\n\x1a\n\x01\x02\x03") == "undecodable"
    assert normalise_icon(encoded(Image.new("1", (2100, 2100)))) == "undecodable"
