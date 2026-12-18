"""Only one instance schedules. A deploy runs two side by side; both creating runs made duplicates."""
import sys, threading, types


class _Lock:
    holder = None


class _Conn:
    def __init__(self):
        self.closed = False

    def execute(self, sql, args=()):
        if self.closed:
            raise RuntimeError("closed")
        if "pg_try_advisory_lock" in sql:
            got = _Lock.holder in (None, self)
            if got:
                _Lock.holder = self
            return types.SimpleNamespace(fetchone=lambda: (got,))
        return types.SimpleNamespace(fetchone=lambda: (1,))

    def close(self):
        self.closed = True
        if _Lock.holder is self:
            _Lock.holder = None


def _runner():
    from dubstudio.runner import Runner
    r = Runner.__new__(Runner)
    r.db = types.SimpleNamespace(url="postgresql://localhost/x")
    r.stop, r.wake, r.lock = threading.Event(), threading.Event(), threading.Lock()
    return r


def test_only_one_instance_leads_until_the_first_lets_go(monkeypatch):
    monkeypatch.setitem(sys.modules, "psycopg", types.SimpleNamespace(connect=lambda *a, **k: _Conn()))
    _Lock.holder = None
    old, new = _runner(), _runner()
    assert old._is_leader() is True
    assert new._is_leader() is False
    old._lead_conn.close()                 # the old process exits
    assert new._is_leader() is True
    old._lead_checked = 0
    assert old._is_leader() is False       # it noticed it lost the lock


def test_sqlite_still_runs_the_boot_work_at_start():
    from dubstudio.runner import Runner
    r = Runner.__new__(Runner)
    r.db = types.SimpleNamespace(url=None)
    ran = []
    r._on_lead = lambda: ran.append(1)
    r._loop = lambda: None
    r._checker_loop = lambda: None
    r.start()
    assert ran == [1] and r._leading is True
