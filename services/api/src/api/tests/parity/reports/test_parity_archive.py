"""The full archive's ZIP bytes and JSON text against Node (docs/port/tools/parity/record_reports_archive.py)."""

import base64
import io
import zipfile
from collections.abc import Callable
from typing import Any

import pytest
from api.common.js_json import to_js_value
from api.reports.archive_folder import ArchiveFolder, collect_bytes, deflated_json_array
from api.reports.zip_writer import Zip64From, ZipEntry, write_zip
from api.tests.parity.conftest import ParityCase, load_parity


@pytest.mark.parametrize("case", load_parity("reports/zip_bytes.expected.json.gz").cases)
@pytest.mark.asyncio
async def test_zip_bytes(case: ParityCase) -> None:
  files, date, *zip64 = case.args
  entries = [ZipEntry(name, base64.b64decode(data)) for name, data in files]
  written = await collect_bytes(write_zip(entries, date=date, zip64_from=Zip64From(**zip64[0]) if zip64 else None))
  assert base64.b64encode(written).decode() == case.result


@pytest.mark.parametrize("case", load_parity("reports/json_text.expected.json.gz").cases)
@pytest.mark.asyncio
async def test_json_text(case: ParityCase) -> None:
  async def fill(push: Callable[[Any], None]) -> None:
    for value in to_js_value(case.args[0]):
      push(value)

  folder = ArchiveFolder()
  folder.file("a.json", await deflated_json_array(fill))
  assert zipfile.ZipFile(io.BytesIO(await collect_bytes(folder.zip()))).read("a.json").decode() == case.result
