"""Vector search over the toll documents stored in pgvector.

corpus.chunks loads the table with the same model, so a query is only comparable
with the stored embeddings when both come through here.
"""

import json
from collections.abc import Callable
from typing import Any, NamedTuple

import boto3
import psycopg
from botocore.config import Config
from psycopg.rows import class_row

REGION = "us-east-1"
MODEL = "amazon.titan-embed-text-v2:0"
DIMENSIONS = 1024
NEAREST = 5
SEARCH = """
SELECT title, publisher, page, effective_from, source_url, text, key, version_id,
  1 - (embedding <=> %(question)s::vector) AS similarity
FROM corpus.chunks
ORDER BY embedding <=> %(question)s::vector, key, chunk
LIMIT %(limit)s
"""


class Found(NamedTuple):
    title: str | None
    publisher: str | None
    page: int | None
    effective_from: str | None
    source_url: str
    text: str
    key: str
    version_id: str
    similarity: float


type Connect = Callable[[], psycopg.Connection[Any]]
type Embed = Callable[[str], list[float]]


def nearest(
    question: str, embed: Embed, connect: Connect, limit: int = NEAREST
) -> list[Found]:
    vector = json.dumps(embed(question))
    with connect() as connection, connection.cursor(row_factory=class_row(Found)) as c:
        return c.execute(SEARCH, {"question": vector, "limit": limit}).fetchall()


def titan(config: Config) -> Embed:
    client = boto3.client(  # pyright: ignore[reportUnknownMemberType]
        "bedrock-runtime", region_name=REGION, config=config
    )

    def embed(text: str) -> list[float]:
        response = client.invoke_model(
            modelId=MODEL,
            body=json.dumps(
                {"inputText": text, "dimensions": DIMENSIONS, "normalize": True}
            ),
        )
        return json.loads(response["body"].read())["embedding"]

    return embed
