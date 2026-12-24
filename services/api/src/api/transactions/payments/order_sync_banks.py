"""Which banks answer in one run of the payment status sync, and the order its payments are read in (BankHealth and readingOrder of
src/lib/payments/orders/sync.ts)."""

from collections import deque
from collections.abc import Iterator, Mapping, Sequence
from typing import Any

UNANSWERED_READS_PER_BANK = 1
"""Reads in a row one bank may leave unanswered in a run (unreachable, a 5xx, a throttle, a timeout) before its payments go last: each may
take the provider's whole timeout, and the bank is no better a second later. One: at two, three banks down together were six timeouts, the
whole budget, before a fourth bank was asked twice. Going last costs a bank that only hiccuped nothing but its place in the run."""

type _Order = Mapping[str, Any]
type _Bank = tuple[str, str]


def _bank_of(order: _Order) -> _Bank:
  """A bank is the BIC the money leaves from and, behind a shared BIC, its sparbank: the provider reaches each through its own
  connection."""
  debtor = order["debtor_snapshot"]
  return debtor["bic"], debtor.get("affiliated_aspsp_id") or ""


class BankHealth:
  """Which banks are answering in this run."""

  def __init__(self) -> None:
    self._in_a_row: dict[_Bank, int] = {}
    self._silent: set[_Bank] = set()

  def answers(self, order: _Order) -> bool:
    """Whether the order's bank has answered since its last UNANSWERED_READS_PER_BANK reads."""
    return self._in_a_row.get(_bank_of(order), 0) < UNANSWERED_READS_PER_BANK

  def unanswered(self, order: _Order) -> None:
    bank = _bank_of(order)
    self._in_a_row[bank] = self._in_a_row.get(bank, 0) + 1
    if self._in_a_row[bank] >= UNANSWERED_READS_PER_BANK:
      self._silent.add(bank)

  def answered(self, order: _Order) -> None:
    """A read of the order's bank that was answered, a refusal included: it is there."""
    self._in_a_row.pop(_bank_of(order), None)

  @property
  def not_answering(self) -> int:
    """Banks that at some point in the run were not answering."""
    return len(self._silent)


def reading_order[O: _Order](orders: Sequence[O], banks: BankHealth) -> Iterator[O]:
  """The banks take turns, each handing over its payment with the oldest answer, and a bank that is not answering is passed over until
  every other bank's payments are read. So no bank waits behind another's slow or failing reads, and a bank with two payments whose read
  always fails still gets its other payments read, after everyone else's. One payment at a time, since a read changes which banks
  answer."""
  queues: dict[_Bank, deque[O]] = {}
  for order in orders:
    queues.setdefault(_bank_of(order), deque()).append(order)
  turns = list(queues.values())
  while waiting := [queue for queue in turns if queue]:
    queue = next((queue for queue in waiting if banks.answers(queue[0])), waiting[0])
    at = next(i for i, turn in enumerate(turns) if turn is queue) + 1
    turns = turns[at:] + turns[:at]
    yield queue.popleft()
