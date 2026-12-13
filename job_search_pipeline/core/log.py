"""Diagnostics go through `logging`, to stderr; a command's own output (counts, matches, reports) is printed to stdout.

Each module logs under its own name below "job_search_pipeline", spelled out because a stage run with `-m` has
`__name__ == "__main__"`. Entry points call setup_logging(); without it, warnings still reach stderr.
"""
import logging
import sys
from typing import TextIO

ROOT_LOGGER = "job_search_pipeline"


class _StderrHandler(logging.StreamHandler):
    """Writes to whatever sys.stderr is now, as print() does, instead of what it was when logging was set up."""

    def __init__(self) -> None:
        logging.Handler.__init__(self)

    @property
    def stream(self) -> TextIO:
        return sys.stderr


def setup_logging(level: int = logging.INFO) -> None:
    """Send the pipeline's log to stderr. The handler is on the package's logger, not the root one, so it neither
    repeats nor changes what libraries such as jobspy log themselves. Safe to call twice."""
    logger = logging.getLogger(ROOT_LOGGER)
    logger.setLevel(level)
    logger.propagate = False
    if not logger.handlers:
        handler = _StderrHandler()
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s: %(message)s", "%H:%M:%S"))
        logger.addHandler(handler)
