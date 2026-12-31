"""The shared analyst contract and deterministic example runner."""

import asyncio
from collections.abc import Awaitable, Callable, Sequence
from importlib.resources import files
from pathlib import Path
from typing import Literal, Protocol

from pydantic import BaseModel, Field

from .data import DataError, Dataset, Evidence, Metric, Query, Table, import_csv

Status = Literal["answered", "clarification", "unavailable"]
Mode = Literal["scripted", "live"]
MAX_QUESTION = 2_000
MAX_HISTORY = 6
MAX_QUERIES = 4
SAMPLE_PROMPTS = (
    "How many rows are in the sample?",
    "What is the total quantity?",
    "What is the average price by category?",
)


class Turn(BaseModel):
    question: str = Field(min_length=1, max_length=MAX_QUESTION)
    answer: str = Field(min_length=1, max_length=4_000)


class Reply(BaseModel):
    status: Status
    answer: str = Field(min_length=1, max_length=4_000)


class Analysis(Reply):
    dataset_id: str
    mode: Mode
    evidence: list[Evidence] = Field(default_factory=list)


class AgentRunner(Protocol):
    mode: Mode

    async def run(
        self,
        question: str,
        history: Sequence[Turn],
        tables: Sequence[Table],
        query: Callable[[Query], Awaitable[Evidence]],
    ) -> Reply: ...


class ScriptedRunner:
    mode: Mode = "scripted"

    async def run(self, question, history, tables, query):
        normalized = question.strip().lower().rstrip("?.")
        if normalized in {"show a preview", "preview"}:
            result = await query(Query(table=tables[0].name, limit=5))
            return Reply(status="answered", answer=f"The preview contains {len(result.rows)} rows.")

        has_sample_shape = len(tables) == 1 and {column.name for column in tables[0].columns} == {
            "quantity",
            "price",
            "category",
        }
        if not has_sample_shape:
            return Reply(
                status="clarification",
                answer="Try “Show a preview”, or configure live mode for questions about this dataset.",
            )

        table = tables[0].name
        if normalized == SAMPLE_PROMPTS[0].lower().rstrip("?"):
            result = await query(Query(table=table, metrics=[Metric(operation="count")]))
            answer = f"The sample contains {result.rows[0][0]} rows."
        elif normalized == SAMPLE_PROMPTS[1].lower().rstrip("?"):
            result = await query(
                Query(table=table, metrics=[Metric(operation="sum", column="quantity")])
            )
            answer = f"The total quantity is {result.rows[0][0]}. Missing quantities are excluded."
        elif normalized == SAMPLE_PROMPTS[2].lower().rstrip("?") or (
            normalized in {"and by category", "what about by category"}
            and history
            and history[-1].question == SAMPLE_PROMPTS[2]
        ):
            result = await query(
                Query(
                    table=table,
                    group_by=["category"],
                    metrics=[Metric(operation="avg", column="price")],
                )
            )
            answer = (
                "Average price by category — "
                + "; ".join(f"{key}: {value}" for key, value in result.rows)
                + "."
            )
        else:
            return Reply(
                status="clarification",
                answer="Try one of the sample questions shown above the chat.",
            )
        return Reply(status="answered", answer=answer)


class Analyst:
    def __init__(self, runner: AgentRunner):
        self.runner = runner

    async def analyze(
        self, dataset: Dataset, question: str, history: Sequence[Turn] = ()
    ) -> Analysis:
        question = question.strip()
        if not 1 <= len(question) <= MAX_QUESTION:
            raise DataError(f"Questions must contain 1–{MAX_QUESTION:,} characters.")
        evidence: list[Evidence] = []
        attempts = 0

        async def query(plan: Query) -> Evidence:
            nonlocal attempts
            attempts += 1
            if attempts > MAX_QUERIES:
                raise DataError("The query budget for this question is exhausted.")
            result = await asyncio.to_thread(dataset.query, plan)
            evidence.append(result)
            return result

        tables = await asyncio.to_thread(dataset.describe)
        reply = await self.runner.run(question, history[-MAX_HISTORY:], tables, query)
        if reply.status == "answered" and not evidence:
            reply = Reply(
                status="clarification",
                answer="I could not verify an answer against this dataset. Try a narrower question.",
            )
        return Analysis(
            **reply.model_dump(), dataset_id=dataset.id, mode=self.runner.mode, evidence=evidence
        )


def load_sample(directory: Path) -> Dataset:
    data = files("data_agent").joinpath("fixtures/example.csv").read_bytes()
    imported = import_csv(data, directory, "bundled-example")
    return Dataset("sample", "Sample CSV", "sqlite", imported.location, ("data",))
