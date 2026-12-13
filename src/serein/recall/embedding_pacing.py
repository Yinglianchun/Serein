"""Rate pacing for indexing requests, never for online recall."""
from collections.abc import Callable
from threading import Lock
from time import monotonic, sleep
from urllib.parse import urlsplit


class _Pacer:
    def __init__(self):
        self.lock = Lock()
        self.last_started = None

    def wait(self, interval: float) -> None:
        with self.lock:
            if self.last_started is not None:
                deadline = self.last_started + interval
                while (remaining := deadline - monotonic()) > 0:
                    sleep(remaining)
            self.last_started = monotonic()


_registry_lock = Lock()
_pacers: dict[tuple, _Pacer] = {}


def index_pacer(endpoint: str, interval_ms: int) -> Callable[[], None] | None:
    if not interval_ms:
        return None
    url = urlsplit(endpoint)
    origin = (url.scheme, url.hostname, url.port or (443 if url.scheme == "https" else 80))
    with _registry_lock:
        pacer = _pacers.get(origin)
        if pacer is None:
            pacer = _pacers[origin] = _Pacer()
    return lambda: pacer.wait(interval_ms / 1000)


def index_embedding_options(settings, interval_ms: int) -> dict:
    options = dict(settings.embedding)
    pace = index_pacer(options["endpoint"], interval_ms) if interval_ms else None
    if pace is not None:
        options["before_request"] = pace
    return options
