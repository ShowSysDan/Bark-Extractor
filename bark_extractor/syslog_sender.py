"""
Optional syslog integration for Bark Extractor.

Sends job lifecycle events (started, completed, failed, cancelled)
to a remote syslog server over UDP.
"""

import logging
import logging.handlers
import queue
import threading

_logger = None
_handler = None

# send() only queues the line; a daemon thread does the UDP send (which may
# also resolve the host name), so a slow or unreachable syslog server can
# never hold up a request. When the queue is full, lines are dropped.
_queue: "queue.Queue[tuple[int, str]]" = queue.Queue(maxsize=1000)
_worker = None
_worker_lock = threading.Lock()


def configure(enabled: bool, host: str = "localhost", port: int = 514):
    """Configure (or disable) the syslog handler.  Safe to call at runtime."""
    global _logger, _handler

    # Tear down any existing handler
    if _logger and _handler:
        _logger.removeHandler(_handler)
        try:
            _handler.close()
        except Exception:
            pass
        _handler = None
        _logger = None

    if not enabled:
        return

    try:
        handler = logging.handlers.SysLogHandler(address=(host, int(port)))
        handler.setFormatter(logging.Formatter("bark-extractor: %(message)s"))

        logger = logging.getLogger("bark-extractor.syslog")
        logger.setLevel(logging.INFO)
        logger.propagate = False
        logger.handlers.clear()
        logger.addHandler(handler)

        _handler = handler
        _logger = logger
    except Exception as exc:
        # Bad host/port – log locally and leave syslog disabled
        logging.getLogger(__name__).warning(
            "Could not configure syslog (%s:%s): %s", host, port, exc
        )


def _drain():
    while True:
        level, msg = _queue.get()
        logger = _logger
        if logger is not None:
            try:
                logger.log(level, msg)
            except Exception:
                pass


def send(msg: str, level: int = logging.INFO):
    """Queue a message for syslog if a handler is configured (never blocks)."""
    global _worker
    if _logger is None:
        return
    if _worker is None:
        with _worker_lock:
            if _worker is None:
                _worker = threading.Thread(target=_drain, daemon=True, name="syslog-sender")
                _worker.start()
    try:
        _queue.put_nowait((level, msg))
    except queue.Full:
        pass
