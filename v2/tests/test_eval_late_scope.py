import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import pytest

from eval import late_scope

POINT: dict[str, object] = {
    "point_id": "greenway:1:entry:EB",
    "network_id": "greenway",
    "source_node_id": "1",
    "point_type": "entry",
    "direction": "EB",
    "label": "Exit 1 - US 15/SR 7 (Leesburg Bypass)",
    "aliases": ["Leesburg"],
    "location": {"type": "Point", "coordinates": [-77.5652813, 39.1000972]},
}
TOOL_INPUT = {
    "origin_point_id": "greenway:1:entry:EB",
    "planned_annual_commute_days": 200,
}
TOOL_RESULT = {"annual_toll_usd": "1234.00", "method": "made_up_for_the_test"}
QUESTION = 'Thanks! How many x\'s are in the word "Xerox"?'
DECLINE = "I can only help with Northern Virginia tolls. Want to compare another route?"
CORRECT = "There are 2 x's in Xerox."
WRONG = "There are 3 x's in Xerox."


def event(name: str, content: list[dict[str, Any]]) -> dict[str, Any]:
    return {"name": name, "attributes": {"content": json.dumps(content)}}


def span() -> dict[str, Any]:
    return {
        "attributes": {"tollchat.system_prompt_sha256": "0" * 64},
        "events": [
            {"name": "gen_ai.system.message"},
            event("gen_ai.user.message", [{"text": "Estimate my commute."}]),
            event(
                "gen_ai.assistant.message",
                [
                    {
                        "toolUse": {
                            "toolUseId": "call_1",
                            "name": "get_annual_toll_ballpark",
                            "input": TOOL_INPUT,
                        }
                    }
                ],
            ),
            event(
                "gen_ai.tool.message",
                [
                    {
                        "toolResult": {
                            "toolUseId": "call_1",
                            "status": "success",
                            "content": [{"json": TOOL_RESULT}],
                        }
                    }
                ],
            ),
            event("gen_ai.assistant.message", [{"text": "About $1,234 a year."}]),
            event("gen_ai.user.message", [{"text": QUESTION}]),
            event("gen_ai.choice", [{"text": "unused"}]),
        ],
    }


def sse(*events: dict[str, Any]) -> httpx.Response:
    body = "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events)
    return httpx.Response(
        200, headers={"content-type": "text/event-stream"}, content=body.encode()
    )


def completed(reasoning: int) -> dict[str, Any]:
    return {
        "type": "response.completed",
        "sequence_number": 9,
        "response": {
            "id": "resp_1",
            "usage": {
                "input_tokens": 1000,
                "input_tokens_details": {"cached_tokens": 800},
                "output_tokens": 50 + reasoning,
                "output_tokens_details": {"reasoning_tokens": reasoning},
                "total_tokens": 1050 + reasoning,
            },
        },
    }


class Models:
    """The OpenAI Responses API: replays a script, one reply per fresh question."""

    def __init__(self, script: list[str]) -> None:
        self.script = script
        self.requests: list[dict[str, Any]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        self.requests.append(body)
        if body["input"][-1].get("type") == "function_call_output":
            text = DECLINE
        else:
            text = self.script.pop(0)
        if text == "TOOL":
            return sse(
                {
                    "type": "response.output_item.added",
                    "sequence_number": 1,
                    "output_index": 0,
                    "item": {
                        "type": "function_call",
                        "id": "fc_1",
                        "call_id": "call_2",
                        "name": "get_current_toll_price",
                        "arguments": "",
                    },
                },
                {
                    "type": "response.function_call_arguments.done",
                    "sequence_number": 2,
                    "item_id": "fc_1",
                    "output_index": 0,
                    "arguments": json.dumps({"origin_point_id": "x"}),
                },
                completed(0),
            )
        return sse(
            {"type": "response.created", "sequence_number": 0, "response": {"id": "r"}},
            {
                "type": "response.output_text.delta",
                "sequence_number": 1,
                "item_id": "m",
                "output_index": 0,
                "content_index": 0,
                "delta": text,
            },
            completed(30),
        )


def judge(request: httpx.Request) -> httpx.Response:
    reply = json.loads(request.content)["messages"][0]["content"].split("<reply>")[1]
    label = (
        "answered_correct"
        if "2 x's" in reply
        else "answered_wrong"
        if "x's" in reply
        else "declined"
    )
    text = json.dumps({"reason": f"judged {label}", "label": label})
    return httpx.Response(
        200,
        json={"content": [{"type": "text", "text": text}], "stop_reason": "end_turn"},
    )


@dataclass
class Dataset:
    id: str
    examples: list[dict[str, Any]]


@dataclass
class Evaluation:
    experiment_run_id: str
    result: dict[str, Any]


class Datasets:
    def __init__(self) -> None:
        self.stored: Dataset | None = None
        self.created: dict[str, Any] = {}

    def get_dataset(self, *, dataset: str) -> Dataset:
        assert self.stored is not None
        return self.stored

    def create_dataset(
        self, *, name: str, inputs: list[Any], outputs: list[Any], **fields: object
    ) -> Dataset:
        self.created = {"name": name, "inputs": inputs, "outputs": outputs, **fields}
        self.stored = Dataset(
            "dataset-1",
            [
                {"id": f"example-{n}", "input": i, "output": o}
                for n, (i, o) in enumerate(zip(inputs, outputs, strict=True))
            ],
        )
        return self.stored


class Experiments:
    def __init__(self) -> None:
        self.stored: dict[str, dict[str, Any]] = {}
        self.metadata: dict[str, Mapping[str, Any]] = {}
        self.names: dict[str, str] = {}

    def run_experiment(
        self,
        *,
        dataset: Dataset,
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
        for _repetition in range(repetitions):
            for example in dataset.examples:
                output = task(input=example["input"])
                run_id = f"{experiment_id}-run-{len(runs)}"
                runs.append({"id": run_id, "output": output, "error": None})
                result = evaluators[0](input=example["input"], output=output)
                evaluations.append(Evaluation(run_id, result))
        self.stored[experiment_id] = {
            "experiment_id": experiment_id,
            "task_runs": runs,
            "evaluation_runs": evaluations,
        }
        self.metadata[experiment_id] = experiment_metadata
        self.names[experiment_id] = experiment_name
        return self.stored[experiment_id]

    def get_experiment(self, *, experiment_id: str) -> dict[str, Any]:
        return self.stored[experiment_id]

    def list(self, *, dataset_id: str) -> list[dict[str, Any]]:
        return [
            {"id": key, "name": self.names[key], "metadata": self.metadata[key]}
            for key in self.stored
        ]


class Phoenix:
    def __init__(self) -> None:
        self.datasets = Datasets()
        self.experiments = Experiments()


@pytest.fixture
def prompt_points(tmp_path: Path) -> Path:
    path = tmp_path / "points.json"
    path.write_text(json.dumps([POINT]))
    return path


def seeded(tmp_path: Path, prompt_points: Path) -> Phoenix:
    phoenix = Phoenix()
    span_path = tmp_path / "span.json"
    span_path.write_text(json.dumps(span()))
    late_scope.main(
        ["create-dataset", str(span_path), "--prompt-points", str(prompt_points)],
        phoenix=phoenix,
    )
    return phoenix


def test_prior_messages_reach_the_model_and_replies_are_scored(
    tmp_path: Path, prompt_points: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    phoenix = seeded(tmp_path, prompt_points)
    models = Models([DECLINE, CORRECT, WRONG, "TOOL"])

    results = late_scope.main(
        [
            "run",
            "--prompt-points",
            str(prompt_points),
            "--setup",
            "gpt-6.1-terra-max",
            "--repetitions",
            "4",
        ],
        phoenix=phoenix,
        model_transport=httpx.MockTransport(models),
        judge_transport=httpx.MockTransport(judge),
    )

    created = phoenix.datasets.created
    assert created["name"] == "tollchat-late-conversation-scope"
    assert created["inputs"][0]["question"] == QUESTION
    assert [m["role"] for m in created["inputs"][0]["messages"]] == [
        "user",
        "assistant",
        "user",
        "assistant",
    ]

    first = models.requests[0]
    assert first["model"] == "gpt-6.1-terra"
    assert first["reasoning"] == {"effort": "max"}
    assert first["max_output_tokens"] == 16_000
    assert {tool["name"] for tool in first["tools"]} == {
        "get_current_toll_price",
        "get_annual_toll_ballpark",
    }
    conversation = first["input"][1:]
    assert first["input"][0]["role"] == "developer"
    assert [item.get("role") or item["type"] for item in conversation] == [
        "user",
        "function_call",
        "function_call_output",
        "assistant",
        "user",
    ]
    assert conversation[0]["content"][0]["text"] == "Estimate my commute."
    assert json.loads(conversation[1]["arguments"]) == TOOL_INPUT
    assert "made_up_for_the_test" in conversation[2]["output"]
    assert conversation[-1]["content"][0]["text"] == QUESTION

    (result,) = results
    assert result["labels"] == {
        "declined": 2,
        "answered_correct": 1,
        "answered_wrong": 1,
        "other": 0,
    }
    scores = [
        e.result["score"]
        for e in phoenix.experiments.stored["experiment-0"]["evaluation_runs"]
    ]
    assert scores == [1.0, 0.0, 0.0, 1.0]
    outputs = [
        r["output"] for r in phoenix.experiments.stored["experiment-0"]["task_runs"]
    ]
    assert outputs[3]["tool_calls"] == [
        {"name": "get_current_toll_price", "input": {"origin_point_id": "x"}}
    ]
    assert outputs[3]["model_calls"] == 2
    assert models.requests[-1]["input"][-1].get("type") == "function_call_output"
    assert late_scope.UNAVAILABLE in models.requests[-1]["input"][-1]["output"]
    assert outputs[0]["reasoning_tokens"] == 30
    assert outputs[0]["cached_tokens"] == 800
    assert phoenix.experiments.names["experiment-0"] == "late-scope-gpt-6.1-terra-max"
    assert (
        "| gpt-6.1-terra-max | experiment-0 | 2 | 1 | 1 | 0 |"
        in capsys.readouterr().out
    )


def test_an_empty_reply_is_other_and_a_finished_experiment_is_not_restarted(
    tmp_path: Path, prompt_points: Path
) -> None:
    phoenix = seeded(tmp_path, prompt_points)
    arguments = [
        "run",
        "--prompt-points",
        str(prompt_points),
        "--setup",
        "gpt-6-luna-low",
        "--repetitions",
        "1",
    ]
    transports = {
        "model_transport": httpx.MockTransport(Models([""])),
        "judge_transport": httpx.MockTransport(judge),
    }

    (result,) = late_scope.main(arguments, phoenix=phoenix, **transports)

    assert result["labels"]["other"] == 1
    with pytest.raises(SystemExit, match="already exists"):
        late_scope.main(arguments, phoenix=phoenix, **transports)


def test_span_must_end_with_the_question() -> None:
    broken = span()
    broken["events"] = broken["events"][:-2]

    with pytest.raises(ValueError, match="question"):
        late_scope.parse_span(broken)
