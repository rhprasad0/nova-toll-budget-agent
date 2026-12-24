"""The retrieval eval over a disposable pgvector; only S3, Titan and Phoenix are fake."""

import inspect
from collections.abc import Callable
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any

import psycopg
import pytest

from agent_tools import document_search
from corpus import chunks
from eval import document_retrieval
from tests import test_corpus_chunks
from tests.test_corpus_chunks import Lake, embed

database = test_corpus_chunks.database
server = test_corpus_chunks.server
lake = test_corpus_chunks.lake

APPLES = "documents/example/apples.html"
PEARS = "documents/example/pears.html"
PLUMS = "documents/example/plums.html"
LIMES = "documents/example/limes.html"


@dataclass
class Phoenix:
    examples: list[dict[str, Any]]
    recorded: dict[str, Any] = field(default_factory=dict[str, Any])

    @property
    def datasets(self) -> "Phoenix":
        return self

    @property
    def experiments(self) -> "Phoenix":
        return self

    def get_dataset(self, *, dataset: str) -> "Phoenix":
        assert dataset == "tollchat-documents"
        return self

    def run_experiment(
        self,
        *,
        dataset: "Phoenix",
        task: Callable[..., Any],
        evaluators: list[Callable[..., Any]],
        **options: object,
    ) -> dict[str, Any]:
        runs: list[dict[str, Any]] = []
        evaluations: list[Any] = []
        for example in dataset.examples:
            run = {"id": f"run-{example['id']}", "dataset_example_id": example["id"]}
            runs.append(run)
            try:
                run["output"] = task(input=example["input"])
            except ConnectionError:
                continue
            available = {
                "input": example["input"],
                "output": run["output"],
                "expected": example["output"],
                "metadata": example["metadata"],
            }
            wanted = inspect.signature(evaluators[0]).parameters
            evaluations += [
                SimpleNamespace(
                    experiment_run_id=run["id"], name=result["name"], result=result
                )
                for result in evaluators[0](
                    **{name: available[name] for name in wanted}
                )
            ]
        self.recorded = {
            **options,
            "experiment_id": "experiment-1",
            "task_runs": runs,
            "evaluation_runs": evaluations,
        }
        return self.recorded


@pytest.fixture
def connect(lake: Lake, database: dict[str, Any]) -> document_search.Connect:
    def connect() -> psycopg.Connection[Any]:
        return psycopg.connect(**database)

    lake.gold(
        {
            APPLES: b"<p>Apples cost two dollars</p>",
            PEARS: b"<p>Pears cost three dollars</p>",
            PLUMS: b"<p>Plums cost four dollars</p>",
            LIMES: b"<p>Limes limes limes limes. Bananas cost a dollar</p>",
            **{
                f"documents/example/{number}.html": b"<p>Bananas cost a dollar</p>"
                for number in range(document_search.NEAREST)
            },
        }
    )
    chunks.load(lake, "bucket", lake.catalog, embed, connect)
    return connect


@pytest.fixture
def case(lake: Lake) -> Callable[..., dict[str, Any]]:
    versions = {key: version for key, version in lake.bodies}

    def case(
        number: int, question: str, *sources: tuple[str, str | None], match: str = "any"
    ) -> dict[str, Any]:
        return {
            "id": f"example-{number}",
            "input": {"question": question},
            "output": {
                "expect": "answer" if sources else "refuse",
                "sources": [
                    {
                        "doc_id": key,
                        "version_id": versions.get(key, "gone"),
                        **({"passage": passage} if passage else {"page": 7}),
                    }
                    for key, passage in sources
                ],
            },
            "metadata": {"case_id": number, "source_match": match},
        }

    return case


def test_hits_misses_stale_and_unanswerable_cases_are_told_apart(
    connect: document_search.Connect,
    case: Callable[..., dict[str, Any]],
    capsys: pytest.CaptureFixture[str],
) -> None:
    apples = (APPLES, "Apples  cost\ntwo dollars")
    phoenix = Phoenix(
        [
            case(1, "Apples cost?", apples, ("documents/example/gone.html", "x")),
            case(2, "Bananas", (PEARS, "Pears cost three dollars")),
            case(3, "Apples pears cost", apples, (PEARS, "Pears cost"), match="all"),
            case(
                4, "Apples apples bananas", apples, (PLUMS, "Plums cost"), match="all"
            ),
            case(5, "Plums cost four", (PLUMS, None)),
            case(6, "Pears", (PEARS, "words the page does not have")),
            case(7, "Apples", ("documents/example/gone.html", "x")),
            case(
                8, "Apples", apples, ("documents/example/gone.html", "x"), match="all"
            ),
            case(9, "Cherries?"),
            case(10, "Apples apples pears", (PEARS, "Pears cost")),
            case(11, "Bananas cost a dollar", (LIMES, "Bananas cost a dollar")),
            case(
                12,
                "Apples pears",
                apples,
                (PEARS, "words it does not have"),
                match="all",
            ),
        ]
    )
    summary = document_retrieval.main(phoenix=phoenix, embed=embed, connect=connect)

    scores = {
        number: [result.get(metric) for metric in document_retrieval.METRICS]
        for number, result in summary["cases"].items()
    }
    assert scores == {
        1: [1, 1, 1, 1],
        2: [0, 0, 0, 0],
        3: [1, 1, 1, 1],
        4: [0, 1, 0, 1],
        5: [1, 1, None, None],
        6: [1, 1, None, None],
        7: [None] * 4,
        8: [None] * 4,
        9: [None] * 4,
        10: [1, 0.5, 1, 0.5],
        11: [0, 0, 0, 0],
        12: [1, 1, None, None],
    }
    assert summary["stale"] == [7, 8]
    assert summary["passage_not_stored"] == [6, 12]
    assert summary["document_recall_at_5"] == round(6 / 9, 4)
    assert summary["document_mrr"] == round(6.5 / 9, 4)
    assert summary["passage_recall_at_5"] == round(3 / 6, 4)
    assert summary["passage_mrr"] == round(3.5 / 6, 4)
    assert summary["document_recall_at_5_cases"] == 9
    assert summary["passage_recall_at_5_cases"] == 6
    assert set(summary["cases"][9]) == {"top_similarity"}
    printed = capsys.readouterr().out
    assert "Cherries" not in printed
    assert "dollars" not in printed


def test_a_failed_case_fails_the_run(
    connect: document_search.Connect, case: Callable[..., dict[str, Any]]
) -> None:
    def unavailable(text: str) -> list[float]:
        raise ConnectionError("Titan is unavailable")

    with pytest.raises(SystemExit, match=r"Cases \[1\] failed"):
        document_retrieval.main(
            phoenix=Phoenix([case(1, "Apples", (APPLES, "Apples"))]),
            embed=unavailable,
            connect=connect,
        )
