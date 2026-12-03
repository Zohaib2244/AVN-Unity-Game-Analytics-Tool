"""Exercise the kept-plus-live read against a facts-only answer at every cursor state."""


def assert_summary_parity(
    storage,
    game_id,
    summary,
    *,
    kept_answer,
    live_answer,
    ingest_more,
    delete_facts,
    partial_rows,
    chunk_rows,
    archive_facts=None,
):
    """Start with a fresh, ingested game and zero kept rows.

    The callbacks take no arguments and share the synthetic game. Disable answer caches and
    request-side refresh before calling this helper so the reads actually see each state.
    ingest_more and delete_facts must commit their changes, leaving at least one fact.
    """
    path = storage.game_path(game_id)

    def state():
        with storage.connect(path) as connection:
            newest = connection.execute("SELECT max(id) FROM analytics_facts").fetchone()[0]
            return summary.current(connection), newest

    def refresh(**limits):
        with storage.connect(path) as connection:
            return summary.refresh(connection, chunk_rows=chunk_rows, **limits)

    def same(stage):
        assert kept_answer() == live_answer(), stage

    through, newest = state()
    assert through == 0 and 0 < partial_rows < newest
    same("nothing kept")

    assert 0 < refresh(max_rows=partial_rows) < newest
    same("part kept")

    assert refresh() == newest
    same("all kept")

    ingest_more()
    through, newest = state()
    assert through < newest
    same("new facts in the live tail")
    assert refresh() == newest
    same("new facts kept")

    delete_facts()
    through, newest = state()
    assert through is None
    same("stale after deletion")
    assert refresh() == newest
    same("rebuilt after deletion")

    if archive_facts is not None:
        before = kept_answer()
        archive_facts()
        through, _ = state()
        assert through == newest
        assert kept_answer() == before, "archived facts already covered by kept rows"
