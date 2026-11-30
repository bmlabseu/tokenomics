"""The ClickHouse client must not be shared across threads.

clickhouse-connect pins a session id per client and raises
"Attempt to execute concurrent queries within the same session" on the second
concurrent query. A process-wide client therefore passes every sequential test
and fails the moment a browser loads a dashboard, because the overview fetches
the current and previous period at once. Whichever request loses the race
returns 500, intermittently, which is the worst way to find out.
"""

from __future__ import annotations

import threading

from analytics import guard


def test_each_thread_gets_its_own_client(monkeypatch):
    built = []

    def fake_build():
        client = object()
        built.append(client)
        return client

    monkeypatch.setattr(guard, "_build_client", fake_build)
    monkeypatch.setattr(guard, "_local", threading.local())
    monkeypatch.setattr(guard, "_client", None)

    seen: dict[int, object] = {}
    barrier = threading.Barrier(4)

    def grab():
        barrier.wait()  # maximise the overlap a shared client would break on
        seen[threading.get_ident()] = guard._clickhouse()

    threads = [threading.Thread(target=grab) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert len(seen) == 4
    assert len(set(map(id, seen.values()))) == 4, "threads shared one client"


def test_one_thread_reuses_its_client(monkeypatch):
    """Per-thread, not per-query: a new client per call would leak connections."""
    monkeypatch.setattr(guard, "_build_client", lambda: object())
    monkeypatch.setattr(guard, "_local", threading.local())
    monkeypatch.setattr(guard, "_client", None)

    assert guard._clickhouse() is guard._clickhouse()


def test_the_process_wide_override_still_wins(monkeypatch):
    """Tests point every thread at a throwaway database through it."""
    sentinel = object()
    monkeypatch.setattr(guard, "_local", threading.local())
    monkeypatch.setattr(guard, "_client", sentinel)

    assert guard._clickhouse() is sentinel
