"""`request.formData()` as Node reads a multipart body, where Starlette's `request.form()` differs."""

from fastapi import Request
from starlette.datastructures import FormData, UploadFile
from starlette.formparsers import MultiPartException, MultiPartParser

from api.middlewares import body_limit


class _FormDataParser(MultiPartParser):
  complete = False

  def on_part_end(self) -> None:
    part = self._current_part
    if part.file is None:
      self.items.append((part.field_name, part.data.decode("utf-8", "replace")))
    else:
      super().on_part_end()

  def on_headers_finished(self) -> None:
    super().on_headers_finished()
    file = self._current_part.file
    if isinstance(file, UploadFile) and file.filename:
      # What a browser escapes in a filename, and nothing else.
      file.filename = file.filename.replace("%0D", "\r").replace("%0A", "\n").replace("%22", '"')

  def on_end(self) -> None:
    self.complete = True


async def read_form_data(request: Request) -> FormData:
  """Raises MultiPartException for a body that is no form, one cut before its closing boundary included. Only the route's
  body limit bounds the fields and their length."""
  parser = _FormDataParser(request.headers, request.stream(), max_fields=float("inf"), max_part_size=body_limit(request.url.path))
  form = await parser.parse()
  if not parser.complete:
    await form.close()
    raise MultiPartException("The body ends before its closing boundary.")
  return form
