"""The RAG explainer describes the search the code really runs."""

from pathlib import Path

from agent_tools import document_search
from corpus import chunks

PAGE = Path(__file__).resolve().parents[1] / "agent/assets/rag.html"
NUMBERS = {5: "five"}
MODELS = {"amazon.titan-embed-text-v2:0": "Amazon Titan Text Embeddings V2"}


def test_the_rag_page_states_the_settings_the_code_uses() -> None:
    page = PAGE.read_text(encoding="utf-8")
    for text in (
        MODELS[document_search.MODEL],
        f"up to {chunks.WINDOW:,} characters",
        f"share about {chunks.OVERLAP:,}",
        f"into {document_search.DIMENSIONS:,} numbers",
        f"the {NUMBERS[document_search.NEAREST]} closest passages",
    ):
        assert text in page, f"update rag.html to say {text!r}"
