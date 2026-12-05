import io
import json

import pytest

from eval import frozen

pytestmark = pytest.mark.live

_REQUESTS = [
    {
        "tool": "get_current_toll_price",
        "input": {
            "origin_point_id": "greenway:1:entry:EB",
            "destination_point_id": "dtr:10:exit:EB",
            "pricing_profile": {
                "vehicle_class": "two_axle_passenger",
                "payment_method": "e_zpass",
                "transponder_mode": "toll",
            },
        },
    }
]


def _run(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> str:
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(_REQUESTS)))
    frozen.main()
    return capsys.readouterr().out


def test_frozen_tools_use_the_pinned_time_and_repeat(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("TOLLCHAT_EVAL_AT", "2026-08-17T16:00:00Z")
    monkeypatch.setenv("PGDATABASE", "nova_toll_v2_bootstrap_test")
    monkeypatch.delenv("PGUSER", raising=False)
    for module, name in (
        (frozen.validate_toll_route, "_connect_to_database"),
        (frozen.current_price_domain, "_current_eastern_time"),
    ):
        monkeypatch.setattr(module, name, getattr(module, name))

    first = _run(monkeypatch, capsys)

    assert _run(monkeypatch, capsys) == first
    payload = json.loads(first)[0]["content"][0]["json"]
    assert payload["evaluated_at"] == "2026-08-17T12:00:00-04:00"
    assert payload["total_usd"] == "9.25"
