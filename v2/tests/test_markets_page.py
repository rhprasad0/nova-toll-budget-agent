"""The local dev server serves the toll markets page and its snapshot."""

import json
import threading
import urllib.error
import urllib.request
from collections.abc import Generator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import NoReturn

import pytest

from agent import dev_chat
from agent.dev_chat import DevChat, create_server

_SYMBOLS = ("i95-nb", "i95-sb", "i66-eb", "i66-wb")


def _no_agent(**_: object) -> NoReturn:
    pytest.fail("the markets page makes no chat turn")


@contextmanager
def _dev_server() -> Generator[str]:
    server = create_server(DevChat(_no_agent), port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        thread.join()
        server.server_close()


def _get(base_url: str, path: str) -> tuple[int, str, bytes]:
    try:
        with urllib.request.urlopen(base_url + path, timeout=5) as response:
            return response.status, response.headers["Content-Type"], response.read()
    except urllib.error.HTTPError as error:
        return error.code, error.headers.get("Content-Type", ""), error.read()


def test_markets_page_is_served_with_the_chat_docked() -> None:
    with _dev_server() as base_url:
        status, content_type, body = _get(base_url, "/markets.html")

    page = body.decode()
    assert status == 200
    assert content_type == "text/html; charset=utf-8"
    assert "Toll markets" in page
    assert 'id="message"' in page


def test_markets_snapshot_is_served_as_a_simulated_fixture() -> None:
    with _dev_server() as base_url:
        status, content_type, body = _get(base_url, "/releases/live/markets.json")

    assert status == 200
    assert content_type == "application/json; charset=utf-8"
    snapshot = json.loads(body)
    assert snapshot["simulated"] is True
    assert isinstance(snapshot["schema_version"], int | str)
    assert isinstance(snapshot["unit"], str)
    assert snapshot["unit"]
    generated_at = datetime.fromisoformat(snapshot["generated_at"])
    assert generated_at.utcoffset() == UTC.utcoffset(generated_at)
    text = json.dumps(snapshot)
    assert all(f'"{symbol}"' in text for symbol in _SYMBOLS)


def test_the_browser_invents_no_price() -> None:
    root = Path(dev_chat.__file__).parent
    generator = "markets" + "-feed"
    assert not (root / f"assets/{generator}.mjs").exists()
    with _dev_server() as base_url:
        assert _get(base_url, f"/assets/{generator}.mjs")[0] == 404
    scripts = [
        *root.glob("*.mjs"),
        *root.glob("*.html"),
        *(root / "assets").glob("markets*"),
    ]
    assert not [path for path in scripts if generator in path.read_text()]
