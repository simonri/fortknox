"""The caller's logger, whichever kind it is: the routes and the cron hand on a structlog logger, the provider webhooks the ported
`createLogger` one."""

from typing import Any

from api.common import logger as ported_logger
from api.logging import Logger

type CallerLog = Logger | ported_logger.Logger


def log_info(log: CallerLog, message: str, **fields: Any) -> None:
  if isinstance(log, ported_logger.Logger):
    log.info(message, fields)
  else:
    log.info(message, **fields)


def log_warning(log: CallerLog, message: str, **fields: Any) -> None:
  if isinstance(log, ported_logger.Logger):
    log.warn(message, fields)
  else:
    log.warning(message, **fields)


def log_error(log: CallerLog, message: str, **fields: Any) -> None:
  if isinstance(log, ported_logger.Logger):
    log.error(message, fields)
  else:
    log.error(message, **fields)
