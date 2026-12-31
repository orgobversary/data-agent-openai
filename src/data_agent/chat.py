"""ChatKit transport and a replaceable, session-local conversation store."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime

from chatkit.server import ChatKitServer
from chatkit.store import NotFoundError, Store
from chatkit.types import (
    AssistantMessageContent,
    AssistantMessageItem,
    ClientEffectEvent,
    Page,
    ProgressUpdateEvent,
    ThreadItemDoneEvent,
    UserMessageItem,
    UserMessageTextContent,
)

from .data import DataError
from .service import MAX_HISTORY, MAX_QUESTION, Analysis, Turn

MAX_THREADS = 16
MAX_ITEMS = 40


def _page[T](entries: dict[str, T], after: str | None, limit: int | None, order: str) -> Page[T]:
    keys = list(entries)
    if order == "desc":
        keys.reverse()
    if after is not None:
        if after not in entries:
            raise NotFoundError(after)
        keys = keys[keys.index(after) + 1 :]
    size = max(1, min(limit or 20, 40))
    selected = keys[:size]
    more = len(keys) > size
    return Page(
        data=[entries[key] for key in selected], has_more=more, after=selected[-1] if more else None
    )


class ThreadStore(Store):
    def __init__(self):
        self.threads = {}
        self.items = {}

    async def load_thread(self, thread_id, context):
        try:
            return self.threads[thread_id]
        except KeyError as exc:
            raise NotFoundError(thread_id) from exc

    async def save_thread(self, thread, context):
        self.threads[thread.id] = thread
        self.items.setdefault(thread.id, {})
        if len(self.threads) > MAX_THREADS:
            await self.delete_thread(next(iter(self.threads)), context)

    async def load_threads(self, limit, after, order, context):
        return _page(self.threads, after, limit, order)

    async def load_thread_items(self, thread_id, after, limit, order, context):
        await self.load_thread(thread_id, context)
        return _page(self.items[thread_id], after, limit, order)

    async def add_thread_item(self, thread_id, item, context):
        await self.save_item(thread_id, item, context)

    async def save_item(self, thread_id, item, context):
        await self.load_thread(thread_id, context)
        items = self.items[thread_id]
        items[item.id] = item
        if len(items) > MAX_ITEMS:
            items.pop(next(iter(items)))

    async def load_item(self, thread_id, item_id, context):
        await self.load_thread(thread_id, context)
        try:
            return self.items[thread_id][item_id]
        except KeyError as exc:
            raise NotFoundError(item_id) from exc

    async def delete_thread(self, thread_id, context):
        await self.load_thread(thread_id, context)
        self.threads.pop(thread_id)
        self.items.pop(thread_id)

    async def delete_thread_item(self, thread_id, item_id, context):
        await self.load_item(thread_id, item_id, context)
        self.items[thread_id].pop(item_id)

    async def save_attachment(self, attachment, context):
        raise NotFoundError("Attachments are disabled.")

    async def load_attachment(self, attachment_id, context):
        raise NotFoundError(attachment_id)

    async def delete_attachment(self, attachment_id, context):
        raise NotFoundError(attachment_id)


@dataclass(frozen=True)
class ChatContext:
    analyze: Callable[[str, list[Turn]], Awaitable[Analysis]]


def _text(message: UserMessageItem) -> str:
    return "\n".join(
        part.text for part in message.content if isinstance(part, UserMessageTextContent)
    ).strip()


class AnalystChat(ChatKitServer[ChatContext]):
    async def respond(self, thread, input_user_message, context):
        if input_user_message is None:
            return
        question = _text(input_user_message)
        page = await self.store.load_thread_items(
            thread.id, None, 2 * MAX_HISTORY + 1, "desc", context
        )
        history = []
        previous = None
        for item in reversed(page.data):
            if item.id == input_user_message.id:
                break
            if isinstance(item, UserMessageItem):
                previous = _text(item)[:MAX_QUESTION]
            elif isinstance(item, AssistantMessageItem) and previous:
                answer = "\n".join(part.text for part in item.content)[:4_000]
                if answer:
                    history.append(Turn(question=previous, answer=answer))
                previous = None

        yield ProgressUpdateEvent(text="Checking the dataset")
        try:
            result = await context.analyze(question, history)
        except DataError as exc:
            answer = str(exc)
            yield ClientEffectEvent(name="analysis", data={"thread_id": thread.id, "evidence": []})
        else:
            answer = (
                "**Scripted walkthrough**\n\n" if result.mode == "scripted" else ""
            ) + result.answer
            yield ClientEffectEvent(
                name="analysis",
                data={"thread_id": thread.id, **result.model_dump(mode="json")},
            )
        yield ThreadItemDoneEvent(
            item=AssistantMessageItem(
                id=self.store.generate_item_id("message", thread, context),
                thread_id=thread.id,
                created_at=datetime.now(UTC),
                content=[AssistantMessageContent(text=answer)],
            )
        )
