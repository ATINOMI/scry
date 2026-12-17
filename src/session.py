"""One worker owns the connection for its entire lifetime."""
from contextlib import ExitStack
from threading import Event

from backend import server, connect
from service import run
from waveform import render


class Session:
    def __init__(self, request, factory=None):
        self.request = request
        self.factory = factory
        self.stack = ExitStack()
        self._backend = None
        self.cancel = Event()
        self.stats = {}

    @property
    def backend(self):
        if self._backend is None:
            if self.factory:
                conn = self.factory()
            else:
                endpoint = self.stack.enter_context(server(self.request))
                conn = connect(self.request, endpoint)
            self._backend = self.stack.enter_context(conn)
        return self._backend

    def execute(self, request, fw):
        stats = self.stats = {}
        try:
            stats.update(run(request, stats, self, fw))
            if request.wave:
                stats["wave"] = render(request.csv, request.wave, allow_single=True,
                                       overview=request.overview)
            return stats
        except Exception:
            self.close()
            raise

    def close(self):
        self._backend = None
        self.stack.close()
