"""A workbook whose sheet1 data is damaged: the port of Accounted's tests/fixtures/damaged-xlsx.ts.

The workbook is zipped with deflate, with the first 16 bytes of sheet1's compressed data overwritten by `fill`. The
xlsx reader's own inflate ran on such a file for minutes (#246). Synthetic rows only. Accounted wrote the workbook
with the xlsx package; here openpyxl writes it, which deflates every part as well.
"""

import io
import struct

from openpyxl import Workbook

_SHEET1 = b"xl/worksheets/sheet1.xml"


def damaged_xlsx(rows: list[list[str]], fill: int = 0x00) -> bytes:
  wb = Workbook()
  ws = wb.active
  assert ws is not None
  ws.title = "Blad1"
  for row in rows:
    ws.append(row)
  out = io.BytesIO()
  wb.save(out)
  data = bytearray(out.getvalue())
  at = 0
  while at + 30 < len(data):
    if struct.unpack_from("<I", data, at)[0] == 0x04034B50:
      name_length, extra_length = struct.unpack_from("<HH", data, at + 26)
      if data[at + 30 : at + 30 + name_length] == _SHEET1:
        if struct.unpack_from("<H", data, at + 8)[0] != 8:
          raise ValueError("sheet1 is not deflated")
        start = at + 30 + name_length + extra_length
        end = min(start + 16, len(data))
        data[start:end] = bytes([fill & 0xFF]) * (end - start)
        return bytes(data)
    at += 1
  raise ValueError("sheet1 not found")
