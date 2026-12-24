"""History management — the policy object and its workflow nodes.

``ContextCompactor`` owns everything about what happens when history
outgrows the model's attention window: where the trigger sits relative to
that window, and how the oversized history is brought back inside it.
``LLMConfig.context_strategy`` picks the action — ``compact`` folds the
oldest prefix into a summary, ``slide`` drops the oldest messages outright.
Both the between-turn node and the between-Step handling inside the agent
loop drive that same object, so one model is described by one threshold.

Under ``compact`` the summary is stored on ``MemoryModel.abstract`` and
rendered back into the system instruction by the train template, so nothing
is injected into the message list and provider message-ordering rules stay
untouched. Under ``slide`` nothing is rendered: the surviving tail is sent
verbatim.

```mermaid
flowchart LR
    A[MemoryModel.messages] -->|over threshold?| B{context_strategy}
    B -->|compact| C[split at newest user message]
    C --> D[summarize prefix, merged with memory.abstract]
    D --> E[memory.abstract]
    B -->|slide| F[drop oldest by weighted estimate]
    F --> G[memory.messages]
    E --> H[train template renders SUMMARY]
```
"""

from dataclasses import dataclass
from time import localtime, strftime, time
from typing import Literal

from amrita_sense import Node
from amrita_sense.logging import logger

from amrita_core.config import AmritaConfig
from amrita_core.consts import ABSTRACT_INSTRUCTION
from amrita_core.contexts import AbilityState, MemoryContext, RespState
from amrita_core.enums import SuspendEnum
from amrita_core.libchat import call_completion, get_last_response, text_generator
from amrita_core.types.content import TextContent
from amrita_core.types.memory import SUMMARY_RETENTION, MemoryModel, SummaryPart
from amrita_core.types.message import (
    CONTENT_LIST_TYPE,
    CONTENT_LIST_TYPE_ITEM,
    Message,
    without_web_tool_history,
)
from amrita_core.types.preset import (
    ModelPreset,
    resolve_max_context,
    resolve_max_output,
)
from amrita_core.types.tool import ToolResult
from amrita_core.usage import SessionUsageProxy


def _count_non_text_blocks(msg: CONTENT_LIST_TYPE_ITEM) -> int:
    """Count the non-text blocks carried by one message."""
    content = getattr(msg, "content", None)
    if not isinstance(content, list):
        return 0
    return sum(1 for block in content if not isinstance(block, TextContent))


def split_history(
    messages: CONTENT_LIST_TYPE,
) -> tuple[CONTENT_LIST_TYPE, CONTENT_LIST_TYPE]:
    """Split history into the compactable prefix and the retained tail.

    The cut lands on the newest ``user`` message, so the tail always starts a
    clean turn and no assistant tool call is ever separated from its tool
    results. Returns ``([], messages)`` when there is nothing to fold.
    """
    cut = 0
    for idx, msg in enumerate(messages):
        if msg.role == "user":
            cut = idx
    return list(messages[:cut]), list(messages[cut:])


@dataclass
class CompactionResult:
    """Outcome of a successful fold."""

    messages: CONTENT_LIST_TYPE
    """History that survives the fold, starting at a clean turn boundary."""

    summary: str
    """The summary that replaces the folded prefix."""


def _summary_day(source_at: float) -> int:
    return int((source_at + 8 * 3600) // 86400)


def _dated_prefix(
    prefix: CONTENT_LIST_TYPE, cutoff: float,
) -> dict[int, tuple[float, CONTENT_LIST_TYPE]]:
    """按原对话日期分组，同一轮的回复和工具结果沿用用户输入的时间。"""
    groups: dict[int, tuple[float, CONTENT_LIST_TYPE]] = {}
    source_at = 0.0
    for message in prefix:
        if isinstance(message, Message) and message.role == "user":
            source_at = message.summary_source_at or 0.0
        if source_at < cutoff:
            continue
        day = _summary_day(source_at)
        earliest, messages = groups.get(day, (source_at, []))
        messages.append(message)
        groups[day] = (min(earliest, source_at), messages)
    return groups


@dataclass
class ContextCompactor:
    """History-management policy and operation for one model.

    Constructed per use site from the live config, preset and run ledger, so
    the trigger always reflects the model actually being called.

    ```mermaid
    flowchart TD
        C[ContextCompactor] --> B[budget: preset window or global fallback]
        C --> T[threshold: budget x compaction_trigger_ratio]
        C --> S[needs_management: measured prompt vs threshold]
        C --> F[compact: summarize prefix, keep tail]
        C --> D[slide: drop oldest by weighted estimate]
    ```
    """

    config: AmritaConfig
    preset: ModelPreset | None = None
    usage: SessionUsageProxy | None = None
    instruction: str = ABSTRACT_INSTRUCTION
    """System prompt handed to the summarizer."""

    @property
    def strategy(self) -> Literal["compact", "slide", "none"]:
        """Which history-management policy this run uses."""
        return self.config.llm.context_strategy

    @property
    def enabled(self) -> bool:
        """Whether any history management runs at all.

        ``none`` disables both policies, so history grows unbounded and the
        provider is left to reject the request. Overflow recovery is skipped
        too: rewriting history is exactly what the user asked not to happen.
        """
        return self.strategy != "none"

    @property
    def budget(self) -> int:
        """Input-token budget: the preset's window, else the global default."""
        if self.preset is None:
            return self.config.llm.session_tokens_windows
        return resolve_max_context(self.preset, self.config)

    @property
    def threshold(self) -> int:
        """Prompt size at which history management is forced.

        Derived from the attention window so the trigger follows the model
        instead of a hand-maintained global number.
        """
        return int(self.budget * self.config.llm.compaction_trigger_ratio)

    @property
    def slide_target(self) -> int:
        """Prompt size ``slide`` trims down to.

        Below ``threshold`` so the trimmed history does not land back on the
        trigger and re-slide on the very next request.
        """
        return int(self.budget * self.config.llm.slide_target_ratio)

    @property
    def message_limit(self) -> int:
        """Message count at which management is forced regardless of tokens.

        The token trigger needs the provider to report usage; this fallback
        covers gateways that report none, and very large windows.
        """
        return self.config.llm.memory_length_limit

    @property
    def summary_preset(self) -> ModelPreset | None:
        """Preset for the summarizer call, with its own output ceiling.

        A reasoning model spends its output budget on thinking before it emits
        any content, so a summary call that inherits a small ``max_output``
        comes back with an empty answer and the fold silently does nothing.
        ``LLMConfig.compaction_max_tokens`` raises the ceiling for this call
        only; ``0`` keeps the preset's own value.
        """
        budget = self.config.llm.compaction_max_tokens
        if self.preset is None or budget <= 0:
            return self.preset
        if resolve_max_output(self.preset, self.config) >= budget:
            return self.preset
        return self.preset.model_copy(update={"max_output": budget})

    def needs_management(self, memory: MemoryModel | None) -> bool:
        """Whether ``memory`` outgrew the budget and has a droppable head.

        Fires on whichever trigger comes first: the prompt size the provider
        reported for the previous request (no local tokenizer needed), or the
        message-count fallback. Shared by both policies — they differ in what
        they do, not in when they start.

        Returns ``False`` when history management is disabled, or when the
        action the active policy would take has nothing to work on: folding
        needs a prefix before the newest turn, sliding needs more than one
        message. Reporting ``True`` in those cases would run the node, reset
        the measurement and change nothing.
        """
        if not self.enabled or memory is None:
            return False
        messages = memory.messages
        if self.strategy == "compact":
            prefix, _ = split_history(messages)
            if not prefix:
                return False
        elif len(messages) <= 1:
            return False
        if self.message_limit > 0 and len(messages) >= self.message_limit:
            return True
        if memory.usage is None:
            return False
        return memory.usage.prompt_tokens >= self.threshold

    def should_compact(self, memory: MemoryModel | None) -> bool:
        """Whether ``memory`` should be folded into a summary.

        True only under the ``compact`` policy: under ``slide`` the caller
        must drop messages instead, and rewriting a verbatim history into a
        summary would be the wrong operation entirely.
        """
        return self.strategy == "compact" and self.needs_management(memory)

    async def summarize(
        self,
        prefix: CONTENT_LIST_TYPE,
        previous: str = "",
        window_start: float | None = None,
    ) -> str:
        """Summarize ``prefix``, merging it into ``previous`` when given.

        ``window_start`` 给定时，摘要只保留这一天之后的内容（本地补丁：历史摘要只留近 7 天）。

        Returns the stripped summary, or an empty string when the model
        produced nothing usable. Callers decide what an empty result means.
        """
        history = without_web_tool_history(prefix)
        body = "".join(f"{it}\n" for it in text_generator(history, split_role=True))
        if previous:
            body = f"【已有摘要】\n{previous}\n【已有摘要结束】\n\n{body}"
        hint = ""
        if window_start is not None:
            hint = (
                f"这是滚动历史摘要：只保留 {strftime('%Y-%m-%d', localtime(window_start))}"
                " 之后（含当天）的信息，更早的内容一律丢弃，不要写进摘要；"
                "输出一份覆盖这段时间的综合摘要，每条带日期。\n"
                "总字数严格控制在 1500～2000 字以内：越早的日期越概括，只保留近期关键话题、人物观点与待续事项，"
                "重复或已翻篇的细节合并精简，不要逐句抄录。\n"
                "不要写入机器人的内部操作日志与流程话术（如记忆库写入/更新/合并、条目 ID 与总数、"
                "表情检索条数、管理员面板反馈记录、旁白汇报等）。\n\n"
            )
        prompt: CONTENT_LIST_TYPE = [
            Message[str](role="system", content=self.instruction),
            Message[str](
                role="user",
                content=(
                    hint
                    + "Make a summary of full informations in message list:"
                    "\n\n```text\n" + body + "\n```"
                ),
            ),
        ]
        response = await get_last_response(
            call_completion(
                prompt,
                preset=self.summary_preset,
                config=self.config,
                usage=self.usage,
            )
        )
        return (response.content or "").strip()

    async def fold(
        self,
        messages: CONTENT_LIST_TYPE,
        previous: str = "",
    ) -> CompactionResult | None:
        """Summarize the foldable prefix and return the surviving history.

        Atomic: the summary is produced first and nothing is returned until a
        non-empty one exists, so a failed summarization leaves the caller's
        history exactly as it was. Returns ``None`` when there is nothing to
        fold or the model returned no summary.
        """
        prefix, tail = split_history(messages)
        if not prefix:
            logger.debug("Compaction skipped: nothing to fold")
            return None
        logger.debug(f"Compacting {len(prefix)} history messages..")
        summary = await self.summarize(prefix, previous)
        if not summary:
            logger.warning(
                "Compaction produced an empty summary, keeping history intact"
            )
            return None
        logger.debug(f"Compaction completed, folded {len(prefix)} messages")
        return CompactionResult(messages=tail, summary=summary)

    async def fold_summary(
        self, messages: CONTENT_LIST_TYPE, parts: list[SummaryPart],
    ) -> tuple[CONTENT_LIST_TYPE, list[SummaryPart]] | None:
        """把窗口内的素材压成一份「最近 7 天综合摘要」（本地补丁）。

        原实现按天各存一条片段，一条跨天建出来的旧摘要（例如「11-11 至 11-18」）只要
        创建时间还在 7 天内，文本里更早的内容就会一直留在提示词里。这里改成：窗口内的
        旧片段先拼成一份「已有摘要」，和窗口内的新素材一起重写成**一条**摘要，
        时间戳取本次压缩时间——7 天内每次压缩都会重写，停止压缩 7 天后整条作废。
        """
        prefix, tail = split_history(messages)
        if not prefix:
            return None
        cutoff = time() - SUMMARY_RETENTION
        kept = sorted(
            (part for part in parts if part.source_at >= cutoff),
            key=lambda part: part.source_at,
        )
        groups = _dated_prefix(prefix, cutoff)
        merged: CONTENT_LIST_TYPE = []
        for day in sorted(groups):
            merged.extend(groups[day][1])
        if not merged:
            return tail, kept
        previous = "\n\n".join(part.text for part in kept)
        summary = await self.summarize(merged, previous, window_start=cutoff)
        if not summary:
            logger.warning("历史摘要返回为空，保留本轮压缩前的对话")
            return None
        return tail, [SummaryPart(source_at=time(), text=summary)]

    async def compact(self, memory: MemoryModel) -> bool:
        """Fold ``memory`` in place, storing the summary on ``abstract``.

        On success the prefix is dropped, ``abstract`` is replaced and the
        measured usage is cleared so the next request measures itself again.
        Returns whether the fold happened.
        """
        memory.expire_summary()
        result = await self.fold_summary(memory.messages, memory.summary_parts)
        if result is None:
            return False
        memory.messages, parts = result
        memory.replace_summary(parts)
        memory.usage = None
        return True

    def _weights(
        self,
        messages: CONTENT_LIST_TYPE,
        non_text_block_weight: int = 1000,
    ) -> list[int]:
        """Per-message character counts, used as the token-share weights.

        A message with no text at all (a bare tool call) still occupies a
        slot in the payload, so the floor is 1 rather than 0 — a zero weight
        would let it be dropped for free while contributing nothing to the
        estimated total.

        Non-text blocks are counted too, at ``non_text_block_weight`` each.
        :func:`text_generator` only reads text, so a tool that returns a
        screenshot contributes zero characters and would be weighted as if it
        were free — yet the image is usually the largest thing in the payload,
        billed at roughly a thousand tokens. The image would then be the last
        message the estimate drops and the first reason the real prompt stays
        over budget. The weight is a nominal proxy, not a measurement: the total
        still comes from the provider, only the split between messages is
        estimated here, and counting an image as a chunk of text keeps that
        split in one unit.
        """
        return [
            max(
                1,
                sum(len(chunk) for chunk in text_generator([msg], full_message=True))
                + non_text_block_weight * _count_non_text_blocks(msg),
            )
            for msg in messages
        ]

    def _estimate(self, messages: CONTENT_LIST_TYPE, reported: int) -> list[int]:
        """Spread the provider's reported prompt size over the messages.

        The provider reports one number for the whole payload, so the split
        can only be estimated. Weighting by character count tracks the real
        distribution far better than a flat average: a long tool result takes
        a large share and a short user turn takes a small one, whereas the
        average would over-drop when the big messages sit at the tail and
        under-drop when they sit at the head.

        The shares are normalized against ``reported``, so the estimate sums
        back to exactly what the provider measured — the only error is in how
        it is distributed between messages, never in the total.
        """
        weights = self._weights(messages)
        total = sum(weights)
        if not total:
            return []
        return [max(1, round(w / total * reported)) for w in weights]

    @staticmethod
    def _tail_is_paired(messages: CONTENT_LIST_TYPE, cut: int) -> bool:
        """Whether every tool result from ``cut`` on still has its call.

        ``libchat._validate_msg_list`` rejects a payload holding a tool result
        whose ``tool_call_id`` no assistant before it declared, so a cut that
        strands one is not a cut the provider will accept.
        """
        declared: set[str] = set()
        for msg in messages[cut:]:
            if isinstance(msg, Message):
                if msg.tool_calls:
                    declared.update(call.id for call in msg.tool_calls)
            elif msg.tool_call_id not in declared:
                return False
        return True

    def _safe_cut(self, messages: CONTENT_LIST_TYPE, cut: int) -> int:
        """Move ``cut`` to a position the provider's validator will accept.

        ``libchat._validate_msg_list`` enforces two invariants on every
        payload, and dropping a prefix can break the first of them:

        1. every ``tool`` result must follow an assistant message that
           declared its ``tool_call_id``;
        2. every ``tool_call_id`` an assistant declared must have a result.

        A turn is self-contained — ``user`` -> ``assistant(tool_calls)`` ->
        ``tool``* -> ``assistant`` — so a turn boundary satisfies both by
        construction, and that is where the cut is placed: at the newest
        ``user`` message at or before the request, or, when that leaves
        nothing to drop, at the next boundary after it. Without the forward
        pass an over-budget history whose first turn is oversized would slide
        forever and never shrink.

        A history that was already inconsistent when it arrived — folded by an
        older version, or written straight to the store — can strand a tool
        result whose declaring call sat in the dropped prefix even at a turn
        boundary. The orphan can sit anywhere in the surviving tail rather
        than only at its head, so every candidate boundary is checked against
        the pairing rule and the nearest one that holds wins. Returns ``0``
        when no boundary holds, which leaves the history alone rather than
        sending a payload the provider would reject outright; a request of
        ``0`` still steps over a head of orphaned tool results, since those
        are invalid wherever the boundary sits.
        """
        if cut >= len(messages):
            return 0
        if cut <= 0:
            #  Nothing was asked for, but a head made of tool results is invalid wherever the boundary sits: nothing precedes index 0, so no assistant can have declared them.
            index = 0
            while index < len(messages) and isinstance(messages[index], ToolResult):
                index += 1
            #  A partial sweep leaves the last orphan in place, and consuming the whole head would leave ``memory.messages`` empty, so the history is left alone.
            return 0 if index >= len(messages) else index
        boundaries = [
            index
            for index in range(1, len(messages))
            if messages[index].role == "user" and self._tail_is_paired(messages, index)
        ]
        backward = [index for index in boundaries if index <= cut]
        if backward:
            return backward[-1]
        forward = [index for index in boundaries if index > cut]
        if forward:
            return forward[0]
        return 0

    def slide(self, messages: CONTENT_LIST_TYPE, reported: int | None = None) -> int:
        """Drop the oldest messages until the history fits again.

        The counterpart to :meth:`compact` under the ``slide`` policy: the
        tail survives verbatim and no extra model call is made, at the cost
        of losing the dropped turns outright.

        Two ways in, one per trigger ``needs_management`` fires on:

        * a usable measurement at or above ``threshold`` — ``reported`` is the
          prompt size the provider measured for the payload these messages
          produced, and the oldest messages are dropped until the weighted
          estimate falls to ``slide_target``;
        * no usable measurement (``None``, or a figure below ``threshold``) —
          the message-count ceiling is what triggered the call, so the history
          is cut down to ``message_limit`` messages instead. Without this the
          fallback fires the node and changes nothing on every request, which
          is exactly the case it exists for: a gateway that reports no usage.

        The caller knows ``reported`` (``memory.usage`` between turns, the
        Step token window inside the agent loop) and the message list alone
        does not carry it.

        The token path reads ``reported`` rather than ``sum(estimates)`` for
        its guard: the shares are rounded to integers, so their sum can land
        a token below the measurement and read as "still fits" when the
        caller already decided otherwise.

        Mutates ``messages`` in place. Returns the number of messages dropped
        (``0`` when nothing moved).
        """
        measured = reported if reported is not None and reported > 0 else None
        if measured is not None and measured >= self.threshold:
            estimates = self._estimate(messages, measured)
            total = sum(estimates)
            need = total - self.slide_target
            consumed = 0
            cut = 0
            while cut < len(messages) - 1 and consumed < need:
                consumed += estimates[cut]
                cut += 1
        else:
            if self.message_limit <= 0:
                return 0
            cut = len(messages) - self.message_limit
            if cut <= 0:
                return 0

        cut = self._safe_cut(messages, cut)
        if cut <= 0:
            return 0
        del messages[:cut]
        logger.debug(f"Slid {cut} messages out of the history window")
        return cut


@Node()
def should_manage_context(ability: AbilityState, mem: MemoryContext) -> bool:
    """Condition node: did the history outgrow the budget this round?

    Shared by both policies — ``compact`` and ``slide`` start at the same
    point and differ only in what they do about it.

    Upstream: LOAD_STATE — must have set `mem.memory`.

    Downstream: MANAGE_CONTEXT — runs only when this returns `True`.
    """
    compactor = ContextCompactor(config=ability.config, preset=ability.preset)
    return compactor.needs_management(mem.memory)


@Node(SuspendEnum.MEMORY)
async def MANAGE_CONTEXT(
    ability: AbilityState, mem: MemoryContext, resp: RespState
) -> None:
    """Bring an oversized history back inside the budget.

    Dispatches on ``LLMConfig.context_strategy``: ``compact`` folds the
    oldest prefix into ``memory.abstract``, ``slide`` drops the oldest
    messages outright. Both clear ``memory.usage`` so the next request
    measures itself instead of re-triggering on a stale figure.

    Context Dependencies:
        * AbilityState — provides config and the active preset.
        * MemoryContext — reads/writes `memory.messages`, `memory.abstract`.
        * RespState — provides the run ledger the summary call reports to.

    Upstream: LOAD_STATE — must have set `mem.memory`.

    Downstream: JINJA2_RENDER — renders the new `memory.abstract` into the
    system instruction.

    Suspend Point: `SuspendEnum.MEMORY`.
    """
    memory = mem.memory
    if memory is None:
        raise RuntimeError(
            "Memory is not set, please run `LOAD_STATE` before managing context"
        )
    compactor = ContextCompactor(
        config=ability.config,
        preset=ability.preset,
        usage=resp.usage,
    )
    if compactor.strategy == "slide":
        #  `None` rather than 0 so a missing measurement falls through to the message-count ceiling instead of reading as "far below the trigger".
        reported = memory.usage.prompt_tokens if memory.usage is not None else None
        compactor.slide(memory.messages, reported)
        #  The measurement described a payload that no longer exists, so it is cleared for the next request.
        memory.usage = None
    else:
        await compactor.compact(memory)


__all__ = [
    "MANAGE_CONTEXT",
    "CompactionResult",
    "ContextCompactor",
    "should_manage_context",
    "split_history",
]
