import os

from offpeakev.state import State, StateStore


def test_only_changes_that_matter_are_forced_onto_the_disk(tmp_path, monkeypatch):
    """A minute-by-minute forced write wears out SD cards. A pause must still be on disk before it is sent."""
    forced, each = [], 2 if os.name == "posix" else 1  # the file, and the folder it is in
    monkeypatch.setattr("offpeakev.state.os.fsync", lambda fd: forced.append(fd))
    store, st = StateStore(tmp_path), State()
    for minute in range(60):
        st.last_tick = f"2026-12-19T18:{minute:02}:00+01:00"
        store.save(st, routine=True)
    assert len(forced) == 1 * each
    assert StateStore(tmp_path).load().last_tick == st.last_tick  # still written every time

    st.pause_owed = True
    store.save(st, routine=True)
    assert len(forced) == 2 * each
    st.total_kwh = 1.2
    store.save(st, routine=True)
    assert len(forced) == 3 * each
    store.save(st)  # right before a command: always
    assert len(forced) == 4 * each
