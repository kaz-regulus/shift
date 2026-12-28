from threading import Lock, Thread
from uuid import uuid4

from shift_planner.services.search_control import SearchControl, SearchStopped, active_search

_jobs = {}
_lock = Lock()


def diagnostic_running():
    with _lock:
        return any(not control.preview.get("done") and not control.stopped.is_set()
                   for _, control in _jobs.values())


def start(app, period_id):
    with _lock:
        for key, (period, control) in list(_jobs.items()):
            if period == period_id:
                control.stop()
                del _jobs[key]
        while len(_jobs) >= 20:
            _, old = _jobs.pop(next(iter(_jobs)))
            old.stop()
        key = uuid4().hex
        control = SearchControl()
        _jobs[key] = period_id, control
    Thread(target=_run, args=(app, period_id, control), daemon=True).start()
    return key


def _run(app, period_id, control):
    from shift_planner.routes.api import diagnose
    token = active_search.set(control)
    try:
        with app.app_context():
            control.check()
            result = diagnose(period_id).get_json()
            control.preview = {**result, "done": True}
    except SearchStopped:
        pass
    except Exception:
        app.logger.exception("Diagnostic job failed")
        control.preview = {**control.preview, "done": True, "error": "診断に失敗しました。"}
    finally:
        active_search.reset(token)


def read(key, cancel=False):
    with _lock:
        entry = _jobs.get(key)
        if not entry:
            return None
        _, control = entry
        if cancel:
            control.stop()
            del _jobs[key]
            return {"stopped": True}
        return dict(control.preview)
