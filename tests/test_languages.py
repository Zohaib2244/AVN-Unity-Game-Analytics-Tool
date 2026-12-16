"""Players by device language: the `language` the SDK sends with session_start."""

from test_backend import AUTH, backend, event, register, send  # noqa: F401

DAYS = {"start": "2026-10-04", "end": "2026-10-04"}


def _start(player, language=None, hour=9, **overrides):
    return event(
        name="session_start",
        device_id=player,
        session_id=f"{player}-{hour}",
        client_ts=f"2026-10-04T{hour:02}:00:00Z",
        params={"session_number": 1, **({"language": language} if language else {})},
        **overrides,
    )


def _languages(admin, game, **params):
    path = f"/v1/games/{game['id']}/insights/summary"
    response = admin.get(path, headers=AUTH, params={**DAYS, **params})
    assert response.status_code == 200, response.text
    return {row["value"]: row["players"] for row in response.json()["languages"]}


def test_players_are_counted_once_by_their_newest_language(backend):  # noqa: F811
    admin, ingest, _ = backend
    game = register(admin)
    events = [
        _start("a", "en-US"),
        _start("a", "pt-BR", hour=11),  # changed the device's language: counted as Portuguese
        _start("b", "pt_PT"),
        _start("c", "EN-PK"),
        _start("cn", "zh-CN"),
        _start("hans", "zh-Hans-HK"),
        _start("tw", "zh-TW"),
        _start("hant", "zh-Hant"),
        _start("old-sdk"),
        _start("odd", "English"),
        event(device_id="a", params={"language": "de"}),  # only session_start says it
    ]
    assert send(ingest, game, events).status_code == 200
    assert _languages(admin, game) == {
        "pt": 2,
        "en": 1,
        "zh-Hans": 2,
        "zh-Hant": 2,
        "unknown": 2,
    }


def test_languages_follow_the_filters(backend):  # noqa: F811
    admin, ingest, _ = backend
    game = register(admin)
    events = [
        _start("new", "fr-FR", app_version="2.0"),
        _start("old", "de-DE", app_version="1.0"),
        _start("tester", "es", environment="editor"),
    ]
    assert send(ingest, game, events).status_code == 200
    assert _languages(admin, game, version="2.0") == {"fr": 1}
    assert _languages(admin, game, not_env="editor") == {"fr": 1, "de": 1}


def test_unknown_comes_last(backend):  # noqa: F811
    admin, ingest, _ = backend
    game = register(admin)
    events = [_start("x"), _start("y"), _start("z", "hi-IN")]
    assert send(ingest, game, events).status_code == 200
    assert list(_languages(admin, game)) == ["hi", "unknown"]
