import ast
import io
import json
import shutil
import tokenize
from decimal import Decimal
from pathlib import Path
from typing import cast

import pytest

from agent_tools import rates
from oracle import build_oracle_data

V2 = Path(__file__).resolve().parents[1]
RATES = V2 / "agent_tools" / "rates.py"
CODE = (
    *sorted((V2 / "agent_tools").glob("*.py")),
    *sorted((V2 / "oracle").glob("*.py")),
)
RUNTIME_COPIES = (
    V2 / "agent-sops" / "nova-toll-pricing-assistant.sop.md",
    V2 / "agent" / "faq.html",
)


def _figures() -> set[str]:
    found: set[str] = set()
    for name, value in vars(rates).items():
        if not name.isupper():
            continue
        values = (
            cast(dict[object, object], value).values()
            if isinstance(value, dict)
            else [value]
        )
        found |= {
            str(item)
            for item in values
            if isinstance(item, str | Decimal) and str(item)
        }
    return found


def _strings(path: Path) -> list[tuple[int, object]]:
    tokens = tokenize.generate_tokens(io.StringIO(path.read_text()).readline)
    return [
        (token.start[0], ast.literal_eval(token.string))
        for token in tokens
        if token.type == tokenize.STRING
    ]


def test_only_rates_py_holds_published_figures() -> None:
    figures = _figures()
    copies = [
        f"{path.relative_to(V2)}:{line}"
        for path in CODE
        if path != RATES
        for line, value in _strings(path)
        if value in figures
    ]

    assert not copies, (
        "These lines restate a figure from v2/agent_tools/rates.py; import it "
        "from there instead: " + ", ".join(copies)
    )


@pytest.mark.parametrize("path", RUNTIME_COPIES, ids=lambda path: path.name)
def test_runtime_copies_state_the_current_vehicle_cost(path: Path) -> None:
    assert f"${rates.VEHICLE_COST_PER_MILE_USD}" in path.read_text(), (
        f"{path.relative_to(V2)} must state the vehicle cost "
        f"${rates.VEHICLE_COST_PER_MILE_USD} from v2/agent_tools/rates.py: update "
        "this file to match. Changing the SOP also needs a new system_prompt "
        "release in v2/agent/contract-manifest.json."
    )


def test_toll_sources_hold_rate_names_not_prices(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    shutil.copytree(build_oracle_data.SOURCE_DIR, tmp_path, dirs_exist_ok=True)
    path = tmp_path / build_oracle_data.SOURCE_FILES["greenway"]
    source = json.loads(path.read_text())
    source["pairs"][0]["charges"][0]["price_peak_usd"] = "9.99"
    path.write_text(json.dumps(source))
    monkeypatch.setattr(build_oracle_data, "SOURCE_DIR", tmp_path)

    with pytest.raises(ValueError, match=r"v2/agent_tools/rates\.py"):
        build_oracle_data.build_points()
