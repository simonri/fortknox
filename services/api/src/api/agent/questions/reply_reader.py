"""Port of src/lib/questions/reply-reader.ts: the outside service that says what a written reply to a question is. Stubs until
agent.api.25, which adds its QUESTION_REPLY_READER_* settings: no company has a reader before that."""

from dataclasses import dataclass
from typing import Literal

from api.agent.questions.types import CompanyQuestion
from api.common.port_stub import PortStub

type ReplyKind = Literal["answer", "dont_know", "later", "question_back", "other"]


@dataclass(frozen=True, slots=True)
class ReplyReading:
  """What the reader made of a written reply. Only question_back carries words of the reader's own, cleaned to be sent on."""

  kind: ReplyKind
  reply: str = ""


def has_reply_reader(company_id: str) -> bool:
  """Whether a reply reader is configured for this company."""
  return False


async def read_reply(*, company_id: str, question: CompanyQuestion, reply_text: str, locale: Literal["sv", "en"]) -> ReplyReading | None:
  """What the company's reply reader makes of a written reply to a question. None when it gave no usable answer in time. Never raises."""
  raise PortStub("src/lib/questions/reply-reader.ts:readReply")
