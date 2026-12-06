import argparse
import importlib
import statistics
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

import httpx

DATASET_NAME = "factory-trial-puzzles"
QUESTIONS = (
    ('How many Rs are in "strawberry"?', "3"),
    ('How many Ss are in "Mississippi"?', "4"),
    ("Which is larger, 9.11 or 9.9?", "9.9"),
    ('Spell "lollipop" backwards.', "popillol"),
    (
        "Alice has 3 brothers and 2 sisters. How many sisters does her brother have?",
        "3",
    ),
)
INSTRUCTIONS = "Reply with only the answer, with no explanation."
MAX_CALLS = 120
REQUEST_TIMEOUT_SECONDS = 150
EXPERIMENT_TIMEOUT_SECONDS = 180
OPENAI_URL = "https://api.openai.com/v1/responses"
ANTHROPIC_URL = "https://api.anthropic.com/v1/messages"
PLACEHOLDER_KEY = "placeholder"

PhoenixClient = Any
PhoenixDataset = Any


@dataclass(frozen=True)
class Setup:
    model: str
    provider: str
    effort: str | None

    @property
    def name(self) -> str:
        return f"{self.model}-{self.effort or 'default'}"

    @property
    def metadata(self) -> dict[str, str]:
        return {
            "model": self.model,
            "provider": self.provider,
            "effort": self.effort or "default",
        }


SETUPS = (
    Setup("gpt-6-luna", "openai", "low"),
    Setup("gpt-6-luna", "openai", "high"),
    Setup("claude-haiku-5-5", "anthropic", "low"),
    Setup("claude-haiku-5-5", "anthropic", "high"),
    Setup("claude-sonnet-5-5", "anthropic", "low"),
    Setup("claude-sonnet-5-5", "anthropic", "high"),
)


def normalize(text: str) -> str:
    return text.strip().removesuffix(".").strip().casefold()


def exact_match(
    output: Mapping[str, Any], expected: Mapping[str, Any]
) -> dict[str, Any]:
    correct = normalize(str(output["reply"])) == normalize(str(expected["answer"]))
    return {
        "score": 1.0 if correct else 0.0,
        "label": "correct" if correct else "wrong",
    }


def _openai_request(
    setup: Setup, question: str
) -> tuple[str, dict[str, str], dict[str, Any]]:
    body: dict[str, Any] = {
        "model": setup.model,
        "instructions": INSTRUCTIONS,
        "input": question,
        "max_output_tokens": 4000,
    }
    if setup.effort:
        body["reasoning"] = {"effort": setup.effort}
    return OPENAI_URL, {"authorization": f"Bearer {PLACEHOLDER_KEY}"}, body


def _anthropic_request(
    setup: Setup, question: str
) -> tuple[str, dict[str, str], dict[str, Any]]:
    body: dict[str, Any] = {
        "model": setup.model,
        "system": INSTRUCTIONS,
        "messages": [{"role": "user", "content": question}],
        "max_tokens": 4000,
    }
    if setup.effort:
        body["output_config"] = {"effort": setup.effort}
    headers = {"x-api-key": PLACEHOLDER_KEY, "anthropic-version": "2023-06-01"}
    return ANTHROPIC_URL, headers, body


def _openai_reply(data: Mapping[str, Any]) -> tuple[str, int, int]:
    if data.get("status") not in (None, "completed"):
        raise RuntimeError(
            f"OpenAI response not completed: {data.get('incomplete_details')}"
        )
    parts = [
        block["text"]
        for item in data["output"]
        if item["type"] == "message"
        for block in item["content"]
        if block["type"] == "output_text"
    ]
    usage = data["usage"]
    return "".join(parts), usage["input_tokens"], usage["output_tokens"]


def _anthropic_reply(data: Mapping[str, Any]) -> tuple[str, int, int]:
    if data.get("stop_reason") not in ("end_turn", "stop_sequence"):
        raise RuntimeError(f"Anthropic stopped with {data.get('stop_reason')}")
    parts = [block["text"] for block in data["content"] if block["type"] == "text"]
    usage = data["usage"]
    return "".join(parts), usage["input_tokens"], usage["output_tokens"]


def ask(http: httpx.Client, setup: Setup, question: str) -> dict[str, Any]:
    build = _openai_request if setup.provider == "openai" else _anthropic_request
    parse = _openai_reply if setup.provider == "openai" else _anthropic_reply
    url, headers, body = build(setup, question)
    started = time.perf_counter()
    response = http.post(
        url, headers=headers, json=body, timeout=REQUEST_TIMEOUT_SECONDS
    )
    latency = time.perf_counter() - started
    response.raise_for_status()
    reply, input_tokens, output_tokens = parse(response.json())
    return {
        "reply": reply,
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "latency_ms": round(latency * 1000),
    }


def make_task(
    http: httpx.Client, setup: Setup
) -> Callable[[Mapping[str, Any]], dict[str, Any]]:
    def task(input: Mapping[str, Any]) -> dict[str, Any]:
        return ask(http, setup, str(input["question"]))

    return task


def ensure_dataset(client: PhoenixClient) -> PhoenixDataset:
    try:
        return client.datasets.get_dataset(dataset=DATASET_NAME)
    except ValueError:
        return client.datasets.create_dataset(
            name=DATASET_NAME,
            dataset_description="Five public puzzle questions for trialling Phoenix experiments.",
            inputs=[{"question": question} for question, _ in QUESTIONS],
            outputs=[{"answer": answer} for _, answer in QUESTIONS],
        )


def summarize(
    client: PhoenixClient,
    setup: Setup,
    experiment_id: str,
    dataset: PhoenixDataset,
    repetitions: int,
) -> dict[str, Any]:
    experiment = client.experiments.get_experiment(experiment_id=experiment_id)
    questions = {
        example["id"]: (example["input"]["question"], example["output"]["answer"])
        for example in dataset.examples
    }
    runs = experiment["task_runs"]
    failed = [run for run in runs if run.get("error")]
    scores = {
        evaluation.experiment_run_id: evaluation.result["score"]
        for evaluation in experiment["evaluation_runs"]
        if evaluation.result is not None
    }
    expected = len(questions) * repetitions
    if failed or len(runs) != expected or len(scores) != expected:
        raise RuntimeError(
            f"{setup.name} experiment {experiment_id} is incomplete: {len(runs)} runs "
            f"({len(failed)} failed) and {len(scores)} scores of {expected}; "
            f"resume it with --setup {setup.name} --resume-experiment {experiment_id}"
        )
    wrong = [
        {
            "question": questions[run["dataset_example_id"]][0],
            "expected": questions[run["dataset_example_id"]][1],
            "reply": run["output"]["reply"],
        }
        for run in runs
        if scores[run["id"]] < 1
    ]
    return {
        "setup": setup.name,
        "experiment_id": experiment_id,
        "score": int(sum(scores.values())),
        "out_of": expected,
        "median_latency_ms": statistics.median(
            run["output"]["latency_ms"] for run in runs
        ),
        "input_tokens": sum(run["output"]["input_tokens"] for run in runs),
        "output_tokens": sum(run["output"]["output_tokens"] for run in runs),
        "wrong": wrong,
    }


def connect() -> PhoenixClient:
    return importlib.import_module("phoenix.client").Client()


def parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--setup", action="append", choices=[s.name for s in SETUPS])
    parser.add_argument("--repetitions", type=int, default=3)
    parser.add_argument(
        "--smoke",
        action="store_true",
        help="ask one question once per setup and record nothing in Phoenix",
    )
    parser.add_argument(
        "--resume-experiment",
        help="finish the missing runs of this experiment; needs exactly one --setup",
    )
    return parser.parse_args(argv)


def main(
    argv: Sequence[str] | None = None,
    *,
    phoenix: PhoenixClient | None = None,
    transport: httpx.BaseTransport | None = None,
) -> list[dict[str, Any]]:
    args = parse_args(argv)
    chosen = [s for s in SETUPS if not args.setup or s.name in args.setup]
    if args.resume_experiment and len(chosen) != 1:
        raise SystemExit("--resume-experiment needs exactly one --setup")
    repetitions = 1 if args.smoke else args.repetitions
    questions = 1 if args.smoke else len(QUESTIONS)
    planned = len(chosen) * questions * repetitions
    if planned > MAX_CALLS:
        raise SystemExit(f"{planned} model calls would pass the {MAX_CALLS} call limit")
    client = phoenix or connect()
    dataset = ensure_dataset(client)
    results: list[dict[str, Any]] = []
    with httpx.Client(transport=transport) as http:
        for setup in chosen:
            task = make_task(http, setup)
            if args.resume_experiment:
                client.experiments.resume_experiment(
                    experiment_id=args.resume_experiment,
                    task=task,
                    evaluators=[exact_match],
                    timeout=EXPERIMENT_TIMEOUT_SECONDS,
                    retries=0,
                )
                experiment_id = args.resume_experiment
            elif args.smoke:
                client.experiments.run_experiment(
                    dataset=dataset,
                    task=task,
                    evaluators=[exact_match],
                    dry_run=1,
                    timeout=EXPERIMENT_TIMEOUT_SECONDS,
                    retries=0,
                )
                continue
            else:
                ran = client.experiments.run_experiment(
                    dataset=dataset,
                    task=task,
                    evaluators=[exact_match],
                    experiment_name=setup.name,
                    experiment_metadata=setup.metadata,
                    repetitions=repetitions,
                    timeout=EXPERIMENT_TIMEOUT_SECONDS,
                    retries=0,
                )
                experiment_id = ran["experiment_id"]
            results.append(
                summarize(client, setup, experiment_id, dataset, repetitions)
            )
    for result in results:
        print(
            f"| {result['setup']} | {result['experiment_id']} | {result['score']}/{result['out_of']} "
            f"| {result['median_latency_ms']} ms | {result['input_tokens']} | {result['output_tokens']} |"
        )
    for result in results:
        for wrong in result["wrong"]:
            print(
                f"wrong: {result['setup']}: {wrong['question']} expected {wrong['expected']!r} got {wrong['reply']!r}"
            )
    return results


if __name__ == "__main__":
    main()
