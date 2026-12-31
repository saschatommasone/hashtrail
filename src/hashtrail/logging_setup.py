"""Structured logging.

Every log event has a name such as "scan.finished" plus key/value fields:

    import structlog
    log = structlog.get_logger(__name__)
    log.info("scan.finished", added=12, removed=3)

Events go to two places:
- a JSON-lines file (one JSON object per line), to search later: on the page "Logs" of the window (see
  log_search.py), or e.g. with jq
- stderr, readable for people: only warnings, or everything with --verbose. What a command
  found out is printed by the command itself, not logged.

Fields that belong to every event of an operation, like the id of the running scan, are
bound once with `structlog.contextvars.bound_contextvars(scan_id=...)` and then appear
on all events logged inside that block.
"""

import logging
import sys
from collections.abc import Sequence
from logging.handlers import WatchedFileHandler
from pathlib import Path

import structlog
from structlog.typing import Processor


class LogFileHandler(WatchedFileHandler):
    """Writes to the log file. If somebody deletes it, a new one is begun with the next event."""

    def emit(self, record: logging.LogRecord) -> None:
        try:
            super().emit(record)
        except OSError:  # it can't be begun, e.g. because its disk is gone: no reason to stop a scan
            self.handleError(record)


def configure_logging(
    log_file: Path | None, verbose: bool = False, extra_handlers: Sequence[logging.Handler] = ()
) -> None:
    """Send log events to `log_file` (if given) as JSON lines, and warnings to stderr.

    `verbose` sends all events to stderr, and adds DEBUG events everywhere, such as one
    event per added, changed or removed file. `extra_handlers` (e.g. the GUI's activity
    panel) get all events as readable lines without colors.
    If the log file can't be written, hashtrail works without it.
    """
    # Steps that add information to every event, wherever it ends up.
    add_event_details = [
        structlog.contextvars.merge_contextvars,  # bound fields such as scan_id and root
        structlog.stdlib.add_log_level,
        structlog.processors.TimeStamper(fmt="iso", utc=True),
    ]
    structlog.configure(
        processors=[
            # Drop events below the configured level right away, so debug calls are cheap.
            structlog.stdlib.filter_by_level,
            *add_event_details,
            # Hand the event over to the standard logging handlers set up below.
            structlog.stdlib.ProcessorFormatter.wrap_for_formatter,
        ],
        logger_factory=structlog.stdlib.LoggerFactory(),
        wrapper_class=structlog.stdlib.BoundLogger,
    )

    console_handler = logging.StreamHandler(sys.stderr)
    console_handler.setLevel(logging.DEBUG if verbose else logging.WARNING)
    console_handler.setFormatter(
        _formatter(structlog.dev.ConsoleRenderer(colors=sys.stderr.isatty()), add_event_details)
    )
    handlers: list[logging.Handler] = [console_handler]

    log_file_problem = None
    if log_file is not None:
        try:
            log_file.parent.mkdir(parents=True, exist_ok=True)
            file_handler = LogFileHandler(log_file, encoding="utf-8")
        except OSError as error:  # e.g. a read-only disk
            log_file_problem = error.strerror
        else:
            file_handler.setFormatter(
                _formatter(structlog.processors.JSONRenderer(), add_event_details, exceptions_as_text=True)
            )
            handlers.append(file_handler)

    for handler in extra_handlers:
        handler.setFormatter(_formatter(structlog.dev.ConsoleRenderer(colors=False), add_event_details))
        handlers.append(handler)

    logging.raiseExceptions = False  # a log file on a full disk is no reason to fill the terminal with errors
    root_logger = logging.getLogger()
    root_logger.handlers = handlers  # replaces handlers from an earlier call
    root_logger.setLevel(logging.DEBUG if verbose else logging.INFO)
    if log_file_problem:
        structlog.get_logger(__name__).warning("log_file.not_written", file=str(log_file), reason=log_file_problem)


def _formatter(renderer: Processor, add_event_details: Sequence[Processor], exceptions_as_text: bool = False) -> logging.Formatter:
    """A logging formatter that renders structlog events (and plain `logging` records)."""
    final_steps = [structlog.stdlib.ProcessorFormatter.remove_processors_meta]
    if exceptions_as_text:
        final_steps.append(structlog.processors.format_exc_info)  # traceback as a JSON string
    final_steps.append(renderer)
    return structlog.stdlib.ProcessorFormatter(
        processors=final_steps,
        # Records from libraries that use plain `logging` get the same details.
        foreign_pre_chain=add_event_details,
    )
