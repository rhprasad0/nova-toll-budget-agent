from collections.abc import Callable, Mapping, Sequence
from typing import Final

OTHER: Final = "other"
SLOTS: Final = 8


def labeller(names: Mapping[str, str], charted: Sequence[str]) -> Callable[[str], str]:
    shown = set(charted)

    def label(agent_id: str) -> str:
        return names.get(agent_id, agent_id) if agent_id in shown else OTHER

    return label
