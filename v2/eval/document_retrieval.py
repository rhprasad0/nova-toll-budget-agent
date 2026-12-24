"""Check that vector search over the stored document chunks finds the expected sources.

Each question in the Phoenix dataset is embedded with the model corpus.chunks loads
with, and the nearest chunks are recorded as one experiment. An answerable case scores
recall and reciprocal rank twice: for the expected document, and for the expected
passage inside a retrieved chunk. A case with source_match "all" is a hit only when
every source is found. An unanswerable case records its top similarity and no score.
A case whose expected version is no longer stored is reported as stale, not a miss.

Case text stays in Phoenix: this prints case IDs and scores only. libpq's PG*
variables choose the server, as for corpus.chunks, and the session is read-only.
"""

import importlib
import json
from collections.abc import Callable, Mapping, Sequence
from statistics import mean
from typing import Any

import psycopg

from corpus import chunks

DATASET_NAME = "tollchat-documents"
EXPERIMENT_NAME = "document-retrieval"
RECALL = f"recall_at_{chunks.NEAREST}"
METRICS = tuple(
    f"{target}_{metric}"
    for target in ("document", "passage")
    for metric in (RECALL, "mrr")
)
STALE = "stale"
TOP_SIMILARITY = "top_similarity"

type Hit = Callable[[Mapping[str, Any]], bool]


def read_only() -> psycopg.Connection[Any]:
    connection = chunks.rds()
    connection.read_only = True
    return connection


def stored_versions(connect: chunks.Connect) -> set[tuple[str, str]]:
    with connect() as connection:
        return set(
            connection.execute(
                "SELECT DISTINCT key, version_id FROM corpus.chunks"
            ).fetchall()
        )


def make_task(
    embed: chunks.Embed, connect: chunks.Connect
) -> Callable[[Mapping[str, Any]], dict[str, Any]]:
    def task(input: Mapping[str, Any]) -> dict[str, Any]:
        found = chunks.nearest(input["question"], embed, connect)
        return {"chunks": [chunk._asdict() for chunk in found]}

    return task


def _from(source: Mapping[str, Any]) -> Hit:
    return lambda chunk: (
        (chunk["key"], chunk["version_id"]) == (source["doc_id"], source["version_id"])
    )


def _quotes(source: Mapping[str, Any]) -> Hit:
    passage = " ".join(source["passage"].split())
    return lambda chunk: _from(source)(chunk) and passage in chunk["text"]


def grade(
    target: str,
    hits: Sequence[Hit],
    retrieved: Sequence[Mapping[str, Any]],
    every: bool,
) -> list[dict[str, Any]]:
    ranks = [
        next((rank for rank, chunk in enumerate(retrieved, 1) if hit(chunk)), None)
        for hit in hits
    ]
    found = [rank for rank in ranks if rank is not None]
    recalled = len(found) == len(ranks) if every else bool(found)
    explanation = f"Ranks of the {len(ranks)} expected sources: {ranks}."
    return [
        {
            "name": f"{target}_{RECALL}",
            "score": float(recalled),
            "label": "hit" if recalled else "miss",
            "explanation": explanation,
        },
        {
            "name": f"{target}_mrr",
            "score": 1 / min(found) if found else 0.0,
            "explanation": explanation,
        },
    ]


def make_evaluator(
    stored: set[tuple[str, str]],
) -> Callable[..., list[dict[str, Any]]]:
    def retrieval(
        output: Mapping[str, Any],
        expected: Mapping[str, Any],
        metadata: Mapping[str, Any],
    ) -> list[dict[str, Any]]:
        retrieved = output["chunks"]
        results: list[dict[str, Any]] = [
            {"name": TOP_SIMILARITY, "score": retrieved[0]["similarity"]}
        ]
        if expected["expect"] != "answer":
            return results
        every = metadata["source_match"] == "all"
        sources = expected["sources"]
        current = [s for s in sources if (s["doc_id"], s["version_id"]) in stored]
        gone = [s["doc_id"] for s in sources if s not in current]
        if not current or (every and gone):
            return [
                *results,
                {
                    "name": STALE,
                    "label": STALE,
                    "explanation": f"Changed or left gold: {', '.join(gone)}.",
                },
            ]
        quoted = [source for source in current if source.get("passage")]
        return [
            *results,
            *grade("document", [_from(s) for s in current], retrieved, every),
            *(
                grade("passage", [_quotes(s) for s in quoted], retrieved, every)
                if quoted
                else []
            ),
        ]

    return retrieval


def summarize(examples: Sequence[Any], ran: Mapping[str, Any]) -> dict[str, Any]:
    cases = {example["id"]: example["metadata"]["case_id"] for example in examples}
    runs = {run["id"]: cases[run["dataset_example_id"]] for run in ran["task_runs"]}
    results: dict[int, dict[str, Any]] = {}
    for evaluation in ran["evaluation_runs"]:
        if evaluation.result is not None:
            case = results.setdefault(runs[evaluation.experiment_run_id], {})
            case[evaluation.name] = evaluation.result.get("score")
    if missing := sorted(set(cases.values()) - set(results)):
        raise SystemExit(f"Cases {missing} failed; the experiment is incomplete.")
    summary: dict[str, Any] = {
        "experiment": EXPERIMENT_NAME,
        "experiment_id": ran["experiment_id"],
        STALE: sorted(case for case, result in results.items() if STALE in result),
    }
    for metric in METRICS:
        scores = [result[metric] for result in results.values() if metric in result]
        summary[metric] = round(mean(scores), 4) if scores else None
        summary[f"{metric}_cases"] = len(scores)
    summary["cases"] = {
        case: {
            name: round(score, 4)
            for name, score in results[case].items()
            if score is not None
        }
        for case in sorted(results)
    }
    return summary


def main(
    *,
    phoenix: Any = None,  # noqa: ANN401
    embed: chunks.Embed | None = None,
    connect: chunks.Connect = read_only,
) -> dict[str, Any]:
    client = phoenix or importlib.import_module("phoenix.client").Client()
    dataset = client.datasets.get_dataset(dataset=DATASET_NAME)
    stored = stored_versions(connect)
    ran = client.experiments.run_experiment(
        dataset=dataset,
        task=make_task(embed or chunks.titan(), connect),
        evaluators=[make_evaluator(stored)],
        experiment_name=EXPERIMENT_NAME,
        experiment_metadata={
            "model": chunks.MODEL,
            "dimensions": chunks.DIMENSIONS,
            "window_characters": chunks.WINDOW,
            "overlap_characters": chunks.OVERLAP,
            "documents": len(stored),
        },
        print_summary=False,
        retries=0,
    )
    summary = summarize(dataset.examples, ran)
    print(json.dumps(summary, indent=2))
    return summary


if __name__ == "__main__":
    main()
