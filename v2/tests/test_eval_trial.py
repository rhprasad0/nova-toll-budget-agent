import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

import httpx
import pytest

from eval import trial

ANSWERS = {
    'How many Rs are in "strawberry"?': "3",
    'How many Ss are in "Mississippi"?': "3",
    "Which is larger, 9.11 or 9.9?": "9.9",
    'Spell "lollipop" backwards.': "POPILLOL.",
    "Alice has 3 brothers and 2 sisters. How many sisters does her brother have?": "  3\n",
}


def providers(requests: list[dict[str, Any]]) -> httpx.MockTransport:
    def handle(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        requests.append({"url": str(request.url), "body": body})
        if request.url.host == "api.openai.com":
            question = body["input"]
            return httpx.Response(
                200,
                json={
                    "status": "completed",
                    "output": [
                        {"type": "reasoning", "summary": []},
                        {
                            "type": "message",
                            "content": [
                                {"type": "output_text", "text": ANSWERS[question]}
                            ],
                        },
                    ],
                    "usage": {"input_tokens": 20, "output_tokens": 7},
                },
            )
        question = body["messages"][0]["content"]
        return httpx.Response(
            200,
            json={
                "stop_reason": "end_turn",
                "content": [
                    {"type": "thinking", "thinking": "hmm"},
                    {"type": "text", "text": ANSWERS[question]},
                ],
                "usage": {"input_tokens": 30, "output_tokens": 9},
            },
        )

    return httpx.MockTransport(handle)


@dataclass
class FakeDataset:
    examples: list[dict[str, Any]]


@dataclass
class Evaluation:
    experiment_run_id: str
    result: dict[str, Any]


class FakeDatasets:
    def __init__(self) -> None:
        self.created: list[str] = []
        self.stored: FakeDataset | None = None

    def get_dataset(self, *, dataset: str) -> FakeDataset:
        if self.stored is None:
            raise ValueError("Dataset not found")
        return self.stored

    def create_dataset(
        self, *, name: str, inputs: list[Any], outputs: list[Any], **_: object
    ) -> FakeDataset:
        self.created.append(name)
        self.stored = FakeDataset(
            [
                {"id": f"example-{index}", "input": i, "output": o}
                for index, (i, o) in enumerate(zip(inputs, outputs, strict=True))
            ]
        )
        return self.stored


class FakeExperiments:
    def __init__(self) -> None:
        self.stored: dict[str, dict[str, Any]] = {}
        self.calls: list[dict[str, Any]] = []

    def run_experiment(
        self,
        *,
        dataset: FakeDataset,
        task: Callable[..., Any],
        evaluators: list[Callable[..., Any]],
        experiment_name: str,
        experiment_metadata: Mapping[str, Any],
        repetitions: int,
        **_: object,
    ) -> dict[str, Any]:
        experiment_id = f"experiment-{len(self.stored)}"
        runs: list[dict[str, Any]] = []
        evaluations: list[Evaluation] = []
        for repetition in range(1, repetitions + 1):
            for example in dataset.examples:
                run_id = f"{experiment_id}-{len(runs)}"
                output = task(input=example["input"])
                runs.append(
                    {
                        "id": run_id,
                        "dataset_example_id": example["id"],
                        "repetition_number": repetition,
                        "output": output,
                    }
                )
                for evaluator in evaluators:
                    result = evaluator(output=output, expected=example["output"])
                    evaluations.append(Evaluation(run_id, result))
        self.calls.append(
            {"name": experiment_name, "metadata": dict(experiment_metadata)}
        )
        self.stored[experiment_id] = {
            "experiment_id": experiment_id,
            "task_runs": runs,
            "evaluation_runs": evaluations,
        }
        return self.stored[experiment_id]

    def get_experiment(self, *, experiment_id: str) -> dict[str, Any]:
        return self.stored[experiment_id]


class FakePhoenix:
    def __init__(self) -> None:
        self.datasets = FakeDatasets()
        self.experiments = FakeExperiments()


def test_task_and_evaluator_run_end_to_end(capsys: pytest.CaptureFixture[str]) -> None:
    requests: list[dict[str, Any]] = []
    phoenix = FakePhoenix()

    results = trial.main(
        [
            "--setup",
            "gpt-6-luna-high",
            "--setup",
            "claude-haiku-5-5-low",
            "--repetitions",
            "2",
        ],
        phoenix=phoenix,
        transport=providers(requests),
    )

    assert phoenix.datasets.created == ["factory-trial-puzzles"]
    assert [call["name"] for call in phoenix.experiments.calls] == [
        "gpt-6-luna-high",
        "claude-haiku-5-5-low",
    ]
    assert phoenix.experiments.calls[0]["metadata"]["effort"] == "high"
    assert phoenix.experiments.calls[1]["metadata"]["model"] == "claude-haiku-5-5"
    assert len(requests) == 20
    assert requests[0]["body"]["reasoning"] == {"effort": "high"}
    assert requests[-1]["body"]["output_config"] == {"effort": "low"}
    for result in results:
        assert result["score"] == 8
        assert result["out_of"] == 10
        assert [w["reply"] for w in result["wrong"]] == ["3", "3"]
        assert result["wrong"][0]["expected"] == "4"
    assert results[0]["input_tokens"] == 200
    assert results[1]["output_tokens"] == 90
    assert "wrong: gpt-6-luna-high" in capsys.readouterr().out


def test_dataset_is_reused() -> None:
    phoenix = FakePhoenix()
    transport = providers([])

    trial.main(
        ["--setup", "gpt-6-luna-low", "--repetitions", "1"],
        phoenix=phoenix,
        transport=transport,
    )
    trial.main(
        ["--setup", "gpt-6-luna-high", "--repetitions", "1"],
        phoenix=phoenix,
        transport=transport,
    )

    assert phoenix.datasets.created == ["factory-trial-puzzles"]


def test_call_limit_is_enforced() -> None:
    with pytest.raises(SystemExit, match="120"):
        trial.main(
            ["--repetitions", "5"], phoenix=FakePhoenix(), transport=providers([])
        )


@pytest.mark.parametrize(
    ("reply", "correct"),
    [("3", True), (" 9.9. ", True), ("POPILLOL.", True), ("4", False), ("", False)],
)
def test_exact_match(reply: str, correct: bool) -> None:
    expected = {
        "answer": "popillol"
        if reply.startswith("POP")
        else "9.9"
        if "9" in reply
        else "3"
    }
    score = trial.exact_match({"reply": reply}, expected)["score"]
    assert score == (1.0 if correct else 0.0)
