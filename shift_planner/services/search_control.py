"""Request-local progress and cooperative cancellation for background searches."""
from contextvars import ContextVar
from threading import Event


class SearchStopped(Exception):
    pass


class SearchControl:
    def __init__(self):
        self.stopped = Event()
        self.solver = None
        self.first_solution = None
        self.improvement = None
        self.initial = {}
        self.preview = {}
        self.tested = set()

    def stop(self):
        self.stopped.set()
        solver = self.solver
        if solver is not None:
            solver.stop_search()

    def check(self):
        if self.stopped.is_set():
            raise SearchStopped()


active_search: ContextVar[SearchControl | None] = ContextVar("active_search", default=None)


def publish(**items):
    control = active_search.get()
    if control:
        control.check()
        control.preview = {**control.preview, **items}


def publish_repair(option):
    control = active_search.get()
    if control:
        publish(repair_options=[*control.preview.get("repair_options", []), option][:3])


def publish_finding(issue, recommendation=None):
    """Keep earlier findings visible while later checks are running."""
    control = active_search.get()
    if control:
        items = {"diagnostic_issues": [*control.preview.get("diagnostic_issues", []), issue]}
        if recommendation:
            items["recommendations"] = [*control.preview.get("recommendations", []), recommendation]
        publish(**items)
