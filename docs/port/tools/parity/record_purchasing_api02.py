"""Re-record the purchasing.api.02 parity fixtures from Accounted's dependencies (PLAN §6.2).

  docs/port/tools/parity/setup.sh                                   # once: the Accounted copy and its node_modules
  python3 -I docs/port/tools/parity/record_purchasing_api02.py      # writes the *.expected.json.gz files

- `parse_eml`: mailparser 3.9.32's simpleParser, as the invoice inbox webhook reads a forwarded eml
  (purchasing_mailparser_oracle.ts#parseEml), over a corpus of hand-built mails: Gmail forward-as-attachment shapes,
  octet-stream attachments typed by extension, body vs attachment decisions (trailing signature text, odd and inline
  dispositions, inline images), html-only, alternative and mixed bodies, charsets, quoted-printable and base64,
  format=flowed, LF-only mails, display names (quoted, encoded, raw UTF-8, groups, several To headers), inline and
  attached message/rfc822 parts, cid: images.
- `html_to_text`: html-to-text 10.0.1's htmlToText with its defaults (purchasing_mailparser_oracle.ts#htmlToText).

The corpus is fixed, so a re-record reproduces the files byte for byte.
"""

import base64
import json
import quopri
import subprocess
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
RUN = HERE / "run.mjs"
OUT = HERE.parents[3] / "services/api/src/api/tests/parity/purchasing"
ORACLE = "parity:purchasing_mailparser_oracle.ts"

H = b"From: a@b.se\r\nSubject: x\r\nMIME-Version: 1.0\r\n"


def _mixed(*parts: bytes, kind: bytes = b"mixed", head: bytes = H, boundary: bytes = b"ZZ") -> bytes:
  out = head + b"Content-Type: multipart/" + kind + b"; boundary=" + boundary + b"\r\n\r\n"
  for part in parts:
    out += b"--" + boundary + b"\r\n" + part + b"\r\n"
  return out + b"--" + boundary + b"--\r\n"


_LONG = "Detta är en lång mening som ska brytas vid åttio tecken eftersom html-to-text radbryter text som standard. " * 3
_RECEIPT_HTML = (
  "<html><head><style>td{}</style></head><body><h2>Tack för ditt köp</h2><table><tr><td>Vara</td><td>199,00 kr</td></tr>"
  + "<tr><td>Moms 25 %</td><td>39,80 kr</td></tr></table><p>Ordernummer: 12345 &ndash; betald med kort</p><p>"
  + _LONG
  + "</p></body></html>"
)
_INNER_MIXED = (
  b"From: Inner <i@x.se>\r\nSubject: inner\r\nContent-Type: multipart/mixed; boundary=II\r\n\r\n--II\r\nContent-Type: text/plain\r\n\r\n"
  + b"inner text\r\n--II\r\nContent-Type: application/pdf; name=in.pdf\r\nContent-Disposition: attachment; filename=in.pdf\r\n\r\n%PDF\r\n--II--\r\n"
)
_INNER_ALT = (
  b'From: "Kvitto \xc3\xa5" <i@x.se>\r\nTo: a@b.se, Team: c@d.se;\r\nDate: Tue, 03 Feb 2026 10:11:12 +0100\r\nSubject: Ditt <kvitto> & mer\r\n'
  + b"Content-Type: multipart/alternative; boundary=JJ\r\n\r\n--JJ\r\nContent-Type: text/plain\r\n\r\ninner text\r\n--JJ\r\nContent-Type: text/html\r\n\r\n"
  + b"<p>inner html</p>\r\n--JJ--\r\n"
)


_DATES = [
  "Sun, 1 Mar 2026 23:59:59 -0800",
  "Mon, 2 Feb 2026 08:00:00 -0000",
  "2 Feb 2026 08:00:00 +0100",
  "Mon, 2 Feb 26 08:00:00 GMT",
  "Mon, 02 Feb 2026 08:00:00 EST",
  "Mon, 02 Feb 2026 08:00 +0200 (CEST)",
  "2026-02-02T08:00:00Z",
  "2026-02-02",
  "Mon,\r\n 2 Feb 2026 08:00:00 +0000",
  "not a date",
  "",
]


def eml_cases() -> list[bytes]:
  return [
    *(f"From: a@b.se\r\nSubject: x\r\nDate: {date}\r\nContent-Type: text/plain\r\n\r\nhej\r\n".encode() for date in _DATES),
    # A forwarded message's header block shows its Date as toUTCString.
    _mixed(
      b"Content-Type: text/plain\r\n\r\nouter",
      b"Content-Type: message/rfc822\r\nContent-Disposition: inline\r\n\r\nFrom: q@x.se\r\nDate: 2 Feb 2026 08:00:00 -0000\r\n\r\ninner",
    ),
    # Gmail forward-as-attachment content: text, an octet-stream pdf, then a trailing signature text part.
    b'From: Spotify <no-reply@spotify.com>\r\nTo: "A, B" <a@b.se>, c@d.se\r\nSubject: Ditt kvitto\r\nMIME-Version: 1.0\r\n'
    + b"Content-Type: multipart/mixed; boundary=XX\r\n\r\n--XX\r\nContent-Type: text/plain\r\n\r\nHej, se bifogat.\r\n--XX\r\n"
    + b"Content-Type: application/octet-stream; name=faktura.pdf\r\nContent-Disposition: attachment; filename=faktura.pdf\r\n"
    + b"Content-Transfer-Encoding: base64\r\n\r\nJVBERi0xLjQK\r\n--XX\r\nContent-Type: text/plain\r\n\r\n-- signatur\r\n--XX--\r\n",
    # An html-only receipt as the root part.
    b"From: Spotify <no-reply@spotify.com>\r\nSubject: Ditt kvitto\r\nDate: Mon, 02 Feb 2026 08:00:00 +0000\r\nMessage-ID: <k1@spotify.com>\r\n"
    + b'Content-Type: text/html; charset=utf-8\r\n\r\n<html><head><style>p{}</style></head><body><h1>Kvitto</h1><p>Summa: 100 kr</p><a href="http://x.se">l\xc3\xa4nk</a>'
    + b"<br>rad\r\n<table><tr><td>Vara</td><td>10,00</td></tr></table><ul><li>ett</li><li>tv\xc3\xa5</li></ul>"
    + b'<img src="x.png" alt="logo"> &amp; &nbsp;slut</body></html>\r\n',
    b'From: "=?utf-8?q?K=C3=A5lle?=" <k@x.se>\r\nTo: undisclosed-recipients:;\r\nSubject: x\r\nContent-Type: multipart/alternative; boundary=YY\r\n\r\n'
    + b"--YY\r\nContent-Type: text/plain\r\n\r\nhej\r\nrad2\r\n--YY\r\nContent-Type: text/html\r\n\r\n<p>hej</p>\r\n--YY--\r\n",
    _mixed(
      b"Content-Type: text/plain\r\n\r\nhej",
      b'Content-Type: text/html\r\n\r\n<p>html <b>del</b></p>',
      b"Content-Type: text/plain; name=note.txt\r\nContent-Disposition: attachment; filename=note.txt\r\n\r\nbilaga",
      b"Content-Type: application/octet-stream; name=bild.JPG\r\n\r\nxx",
      b"Content-Type: application/octet-stream; name=okand.zzz\r\n\r\nxx",
    ),
    _mixed(b"Content-Type: text/plain\r\n\r\nouter", b"Content-Type: message/rfc822\r\n\r\n" + _INNER_MIXED),
    _mixed(
      b"Content-Type: text/plain\r\n\r\nouter", b"Content-Type: message/rfc822\r\nContent-Disposition: attachment; filename=fw.eml\r\n\r\n" + _INNER_MIXED
    ),
    _mixed(b"Content-Type: text/plain\r\n\r\nouter", b"Content-Type: message/rfc822\r\nContent-Disposition: inline\r\n\r\n" + _INNER_MIXED),
    _mixed(
      b"Content-Type: text/plain\r\n\r\nouter",
      b"Content-Type: message/rfc822\r\nContent-Disposition: inline\r\nContent-Transfer-Encoding: base64\r\n\r\nRnJvbTogeEB5LnNlDQoNCmhpDQo=",
    ),
    _mixed(b"Content-Type: text/html\r\n\r\n<p>outer</p>", b"Content-Type: message/rfc822\r\nContent-Disposition: inline\r\n\r\n" + _INNER_ALT),
    _mixed(b"Content-Type: message/rfc822\r\nContent-Disposition: inline\r\n\r\nFrom: q@x.se\r\nSubject: only\r\n\r\nplain inner"),
    H + b"Content-Type: text/plain; format=flowed\r\n\r\nthis is a long \r\nflowed line\r\n> quoted \r\n> more\r\n",
    H + b"Content-Type: text/plain; format=flowed; delsp=yes\r\n\r\nthis is a lo \r\nng line\r\n \r\n-- \r\nsig\r\n",
    H + b"Content-Type: text/plain\r\n\r\nhej\r\n",
    _mixed(b"Content-Type: text/html\r\n\r\n<p>only html</p>"),
    _mixed(
      b'Content-Type: text/html; charset=utf-8\r\n\r\n<p>Hej <img src="cid:logo"></p>',
      b"Content-Type: image/png\r\nContent-ID: <logo>\r\nContent-Transfer-Encoding: base64\r\n\r\n" + base64.b64encode(b"\x89PNG" + b"0" * 50),
      kind=b"related",
    ),
    H
    + b"Content-Type: text/plain; charset=iso-8859-1\r\nContent-Transfer-Encoding: base64\r\n\r\n"
    + base64.b64encode("Här är kvittot\r\nSumma 100 kr\r\n".encode("latin-1"))
    + b"\r\n",
    H
    + b"Content-Type: text/html; charset=utf-8\r\nContent-Transfer-Encoding: quoted-printable\r\n\r\n"
    + quopri.encodestring(_RECEIPT_HTML.encode()).replace(b"\n", b"\r\n")
    + b"\r\n",
    _mixed(b"Content-Type: text/plain\r\n\r\nbody", b"X-Nothing: 1\r\n\r\nno content type here"),
    b'From: "Doe, John" <j@x.se>\r\nTo: =?utf-8?q?K=C3=A5lle_Anka?= <k@x.se>, team: a@x.se, b@x.se;\r\nTo: "Citat \\"x\\"" <q@x.se>\r\n'
    + b"Subject: =?utf-8?q?R=C3=A4kning?=\r\nContent-Type: text/plain\r\n\r\nhej\r\n",
    b"From: first@x.se\r\nFrom: Second <second@x.se>\r\nSubject: one\r\nSubject: two\r\nContent-Type: text/plain\r\n\r\nhej\r\n",
    _mixed(
      b"Content-Type: text/plain; name=body.txt\r\nContent-Disposition: inline; filename=body.txt\r\n\r\ninline text",
      b"Content-Type: text/html\r\nContent-Disposition: attachment; filename=k.html\r\n\r\n<p>k</p>",
      b"Content-Type: text/plain\r\nContent-Disposition: foo\r\n\r\nodd",
    ),
    _mixed(
      b'Content-Type: text/plain; charset=utf-8\r\n\r\nH\xc3\xa4r kommer <html> & "citat" \xe2\x82\xac 5 \xf0\x9f\x98\x80\r\n\r\n\r\nny paragraf  \r\nrad',
      b"Content-Type: text/html; charset=utf-8\r\n\r\n<p>html del</p>",
      b"Content-Type: application/octet-stream\r\n\r\nnofilename",
      b'Content-Type: application/octet-stream; name="Faktura 2026.PDF"\r\n\r\nx',
      b"Content-Type: application/octet-stream; name=README\r\n\r\nx",
      b"Content-Type: application/octet-stream\r\nContent-Disposition: attachment; filename*=utf-8''kvitto%20%C3%A5.jpg\r\n\r\nx",
    ),
    b"From: a@b.se\r\nSubject: x\r\nDate: Sun, 1 Mar 2026 23:59:59 -0800\r\nMessage-ID: abc@x.se\r\nContent-Type: text/plain\r\n\r\nhej\r\n",
    _mixed(
      _mixed(b"Content-Type: text/plain\r\n\r\nalt text", b"Content-Type: text/html\r\n\r\n<p>alt html</p>", kind=b"alternative", head=b"", boundary=b"AA"),
      b"Content-Type: application/pdf; name=f.pdf\r\nContent-Disposition: attachment; filename=f.pdf\r\n\r\n%PDF",
      b"Content-Type: text/plain\r\n\r\n-- \r\nSignatur",
    ),
    b"From: a@b.se\nSubject: lf only\nContent-Type: multipart/mixed; boundary=QQ\n\n--QQ\nContent-Type: text/plain\n\nlf body\nrad 2\n--QQ\n"
    + b"Content-Type: message/rfc822\n\nFrom: x@y.se\nSubject: inner\n\ninner\n--QQ--\n",
    H + b"Content-Type: text/html\r\n\r\n<div>emoji \xf0\x9f\x98\x80 <b>fet</b></div><ol><li>ett</li><li>tv\xc3\xa5</li></ol>\r\n",
    # iso-8859-1 and latin1 are windows-1252 to iconv-lite, in the body and in encoded-words.
    b"From: =?iso-8859-1?Q?=80uro?= <e@x.se>\r\nSubject: =?iso-8859-1?Q?=80_=E5?=\r\nContent-Type: text/plain; charset=iso-8859-1\r\n\r\nx \x80\x96 \xe5\r\n",
    b"From: =?latin1?Q?=80?= <e@x.se>\r\nSubject: =?LATIN1?B?gOU=?=\r\nContent-Type: text/plain; charset=latin1\r\n\r\n\x80 \x9f\r\n",
    b"From: a@b.se\r\nSubject: x\r\nContent-Type: text/plain; charset=ISO_8859-1\r\n\r\n\x80\x85 \xff\r\n",
    # Comments as display names, and a malformed address.
    b"From: asa@x.se (Asa X)\r\nSubject: x\r\nContent-Type: text/plain\r\n\r\nhej\r\n",
    b"From: e@x.se (Kund, AB)\r\nTo: k@x.se (Kalle)\r\nSubject: x\r\nContent-Type: text/plain\r\n\r\nhej\r\n",
    b'From: "Name" <bad@>\r\nSubject: x\r\nContent-Type: text/plain\r\n\r\nhej\r\n',
    b"From: Kalle Anka <k@x.se> (kommentar)\r\nTo: (bara kommentar) k@x.se, <>\r\nSubject: x\r\nContent-Type: text/plain\r\n\r\nhej\r\n",
    b"From: bare name only\r\nSubject: x\r\nContent-Type: text/plain\r\n\r\nhej\r\n",
    # A delivery report keeps its delivery-status part's text.
    _mixed(
      b"Content-Type: text/plain\r\n\r\nbounce",
      b"Content-Type: message/delivery-status\r\n\r\nReporting-MTA: dns; x\r\n\r\nFinal-Recipient: rfc822; a@b",
      kind=b"report; report-type=delivery-status",
    ),
    # Only base64 and quoted-printable are decoded: uuencode passes through.
    _mixed(
      b"Content-Type: text/plain\r\n\r\nbody",
      b"Content-Type: application/octet-stream; name=a.bin\r\nContent-Disposition: attachment; filename=a.bin\r\n"
      + b"Content-Transfer-Encoding: x-uuencode\r\n\r\nbegin 644 a.bin\r\n#86)C\r\n`\r\nend",
    ),
    # A Content-Type the stdlib cannot parse is kept as written.
    _mixed(
      b"Content-Type: text/plain\r\n\r\nbody",
      b"Content-Type: pdf\r\nContent-Disposition: attachment; filename=a.pdf\r\n\r\n%PDF",
      b"Content-Type: Application/PDF; name=b.pdf\r\nContent-Disposition: attachment; filename=b.pdf\r\n\r\n%PDF",
    ),
    # A Message-Id with two ids is kept whole.
    b"From: a@b.se\r\nSubject: x\r\nMessage-Id: <a@x> <b@y>\r\nContent-Type: text/plain\r\n\r\nhej\r\n",
    b"From: a@b.se\r\nSubject: x\r\nMessage-Id: plain@id\r\nMessage-ID: <last@id>\r\nContent-Type: text/plain\r\n\r\nhej\r\n",
    _mixed(b"Content-Type: text/html\r\n\r\n<p>first html</p>", b"Content-Type: text/html\r\n\r\n<p>second html</p>"),
    # A body-only forwarded receipt with a signature logo next to it.
    _mixed(
      _mixed(
        b"Content-Type: text/plain\r\n\r\nKvitto 250 kr",
        b"Content-Type: text/html\r\n\r\n" + _RECEIPT_HTML.encode(),
        kind=b"alternative",
        head=b"",
        boundary=b"AB",
      ),
      b"Content-Type: image/png; name=logo.png\r\nContent-Disposition: inline; filename=logo.png\r\n"
      + b"Content-ID: <logo@x>\r\nContent-Transfer-Encoding: base64\r\n\r\n"
      + base64.b64encode(b"\x89PNG" + b"0" * 200),
      kind=b"related",
      head=b"From: Butik <kvitto@butik.se>\r\nTo: mig@x.se\r\nSubject: Ditt kvitto\r\n",
    ),
  ]


def html_cases() -> list[str]:
  return [
    "<p>hej</p>",
    _RECEIPT_HTML,
    "<div>" + _LONG + "</div>",
    "<p>" + "x" * 120 + " och undefinedxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx</p>",
    "<ol start=3><li>a<ul><li>nested</li><li>two</li></ul></li><li>b</li></ol>"
    + "<ol type=i><li>x</li><li>y</li><li>z</li><li>w</li></ol><ol type=A><li>q</li></ol>",
    "<blockquote><p>citat</p><p>rad 2</p></blockquote><hr><pre>  pre\n   text  </pre>after",
    "no body <b>bold</b> <i>it</i>",
    "<p>one<p>two<div>three</div></p></p>",
    '<a href="mailto:a@b.se">mejla</a> <a href="#top">top</a> <a href="https://e.se"></a> <a href="https://f.se"><img src="i.png"></a>',
    "<h2>Rubrik <span>med span</span></h2><h4>liten</h4><p>emoji \U0001f600\U0001f600 test</p>",
    "<ul>\n  <li>a</li>\n  <!-- c -->\n  <li>b</li>\n</ul>",
    "<table><tr><td><p>cell p</p></td><td>c2</td></tr></table><p>a<wbr>b</p>",
    "<body><p>first</p></body><body><p>second</p></body>",
    "text<br/>more<br><br>end</br>x",
    "<svg><rect/><text>svgtext</text></svg><div/>after div",
    "&lt;script&gt; &#128512; &eacute; &notanentity; &amp",
    "<p>  nbsp words</p><p>​zero</p>",
    "<script>var x = 1;</script><style>p{}</style><p>p</p>",
    "<center>c</center><font>f</font><h3>" + "rubrik " * 20 + "</h3>",
    "<li>orphan</li><td>cell</td>",
    "<ul><li>" + _LONG + "</li></ul><blockquote>" + _LONG + "</blockquote>",
    "<title>T</title><p>no body tag</p>",
    "",
    # HTML5 attribute-mode entities: a legacy name before "=" or an alphanumeric stays as written.
    '<a href="https://x.se/?a=1&timestamp=2&region=SE&param=3&copy=4&amp=5&lt;x">l\u00e4nk</a>',
    '<img src="i.png?x&times=1" alt="a&reg=b &reg; &copy c">',
    "<p>text &copy2026 &times; &timesx &notit; &not; &amp</p>",
    "<a href='x?a&ampb'>q</a> <a href=y&gt>r</a> <a href=\"z&#65;&#x42;&#0;&#xD800;\">s</a>",
    "<p>&#128512; &#x80; &#150; &#0; &#xFFFFFF; &NotANamed;</p>",
  ]


def _record(export: str, cases: list[list[str]], out_name: str) -> None:
  with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as fh:
    json.dump({"cases": [{"args": args} for args in cases]}, fh)
    fixture = fh.name
  subprocess.run(["node", str(RUN), ORACLE, export, fixture, "--out", str(OUT / out_name)], check=True)


def main() -> None:
  OUT.mkdir(parents=True, exist_ok=True)
  _record("parseEml", [[base64.b64encode(eml).decode("ascii")] for eml in eml_cases()], "parse_eml.expected.json.gz")
  _record("htmlToText", [[html] for html in html_cases()], "html_to_text.expected.json.gz")


if __name__ == "__main__":
  main()
