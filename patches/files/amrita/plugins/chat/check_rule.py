from __future__ import annotations

import contextlib
import random
import time
from typing import Any, cast

import nonebot
from nonebot import get_driver, logger
from nonebot.adapters import Bot as BaseBot
from nonebot.adapters import Event as BaseEvent
from nonebot.adapters import Message as BaseMessage
from nonebot_plugin_amrita.memory import MemorySchema
from typing_extensions import override

from amrita.platform import registry
from amrita.platform.di import OptionalEnvelopeNBDep
from amrita.platform.dto import MESSAGE, PRIVATE, Envelope, Scope
from amrita.platform.shim import envelope_from
from amrita.plugins.chat.utils.libchat import usage_enough
from amrita.plugins.chat.utils.lock import get_session_lock
from amrita.plugins.chat.utils.sql import get_uni_id
from amrita.plugins.perm.API.admin import is_lp_admin_for

from .config import config_manager
from .utils.context_store import append_context_record
from .utils.data_access import get_group_config, get_memory, update_memory
from .utils.debounce import has_active_batch
from .utils.format import format_msg_tagged
from .utils.functions import (
    format_current_datetime,
    is_card_only_message,
    synthesize_message,
)
from .utils.preset import is_multimodal_enabled

nb_config = get_driver().config


class FakeEvent(BaseEvent):
    """伪事件类，用于模拟用户事件"""

    time: int = 0
    self_id: int = 0
    post_type: str = ""
    user_id: int

    @override
    def get_type(self) -> str:
        return self.post_type

    @override
    def get_event_name(self) -> str:
        return "FakeEvent"

    @override
    def get_event_description(self) -> str:
        return f"FakeEvent(user_id={self.user_id})"

    @override
    def get_user_id(self) -> str:
        return str(self.user_id)

    @override
    def get_session_id(self) -> str:
        return str(self.user_id)

    @override
    def get_message(self) -> BaseMessage:
        raise ValueError("Event has no message!")

    @override
    def is_tome(self) -> bool:
        return False


def _raw_message_id(env: Envelope) -> int:
    raw = env.raw
    mid = getattr(raw, "message_id", 0) or getattr(env, "message_id", 0) or 0
    try:
        return int(mid)
    except (TypeError, ValueError):
        return 0


def _id_int(value: str) -> int | str:
    return int(value) if value.isdigit() else value


def _is_to_me(env: Envelope) -> bool:
    """判断入站信封是否 @ 了机器人或被适配器判定为 to_me。"""
    if env.self_id and env.self_id in env.mention_ids:
        return True
    if env.self_id:
        for part in env.parts:
            if part.kind != "text":
                continue
            entities = part.meta.get("entities")
            if not isinstance(entities, list):
                continue
            for entity in entities:
                if not isinstance(entity, dict):
                    continue
                if entity.get("type") != "text_mention":
                    continue
                user = entity.get("user")
                if isinstance(user, dict) and str(user.get("id", "")) == env.self_id:
                    return True
    if env.raw is not None:
        raw_is_tome = getattr(env.raw, "is_tome", None)
        if callable(raw_is_tome):
            with contextlib.suppress(Exception):
                if raw_is_tome():
                    return True
    return False


async def is_bot_globally_enabled(env: OptionalEnvelopeNBDep) -> bool:
    """仅检查全局开关与功能开关，不检查每群的 enable 标记。"""
    if env is None:
        return False
    if not config_manager.config.enable:
        return False
    if env.is_group and not config_manager.config.function.enable_group_chat:
        return False
    if not env.is_group and not config_manager.config.function.enable_private_chat:
        return False
    with contextlib.suppress(Exception):
        if env.actor.user_id in nonebot.get_bots():
            from amrita.plugins.chat.utils import wake_policy

            if not wake_policy.is_proactive(_raw_message_id(env)):
                return False
    return True


async def is_bot_enabled(env: OptionalEnvelopeNBDep) -> bool:
    if env is None or not await is_bot_globally_enabled(env):
        return False
    if env.scope.kind == "group":
        data = await get_group_config(env.scope)
        return data.enable
    return True


async def is_group_admin(
    env: OptionalEnvelopeNBDep, bot: BaseBot | None = None
) -> bool:
    if env is None or not env.is_group:
        return False
    actor = env.actor
    if not actor.role_known and bot is not None:
        port = registry.get_adapter(env.adapter) if env.adapter else None
        if port is None:
            port = registry.resolve_bot(bot)
        if port is not None:
            try:
                actor = await port.resolve_role(bot, env.scope, actor)
            except Exception:
                logger.warning(
                    f"获取群成员信息失败: {env.scope.id} {env.actor.user_id}"
                )
    if actor.role_known and actor.role != "member":
        return True
    return await is_lp_admin_for(env)


async def is_bot_admin(env: OptionalEnvelopeNBDep) -> bool:
    return await is_lp_admin_for(env)


async def is_group_admin_if_is_in_group(
    env: OptionalEnvelopeNBDep, bot: BaseBot | None = None
) -> bool:
    if env is None:
        return False
    if env.is_group:
        return await is_group_admin(env, bot)
    return True


async def should_respond_to_message(env: OptionalEnvelopeNBDep, bot: BaseBot) -> bool:
    """根据配置、归一化信封和节奏策略判断是否需要回复"""
    if env is None or env.kind != MESSAGE:
        return False
    uni_id = get_uni_id(env)
    lock = get_session_lock(uni_id)
    async with lock:
        #  纯 xml/json 卡片没有可读正文，不进模型也不落上下文
        if is_card_only_message(env.parts):
            return False
        message_text = env.text.strip()
        msg_id = _raw_message_id(env)

        from amrita.plugins.chat.utils import wake_policy

        if not env.is_group:
            if wake_policy.seen_in_wait(f"p{env.actor.user_id}", msg_id):
                return False
            if wake_policy.silent_mode() and not await is_bot_admin(env):
                return False
            return True

        gkey = _id_int(env.scope.id)
        ukey = _id_int(env.actor.user_id)

        if wake_policy.is_proactive(msg_id):
            return True

        wake_policy.note_message(gkey, message_text)
        wake_policy.note_message_id(gkey, msg_id, ukey)

        #  已处于防抖批次中：后续消息（含未命中关键词的图片）放行，由 entry 并入当前批次
        if has_active_batch(env):
            return True

        direct = None
        if "at" in config_manager.config.autoreply.keywords:
            if _is_to_me(env):
                direct = "at"
        if direct is None and config_manager.config.autoreply.keywords_mode == "starts_with":
            if message_text.startswith(
                tuple(i for i in config_manager.config.autoreply.keywords if i != "at")
            ):
                direct = "keyword"
        elif direct is None and config_manager.config.autoreply.keywords_mode == "contains":
            if any(
                keyword in message_text
                for keyword in config_manager.config.autoreply.keywords
                if keyword != "at"
            ):
                direct = "keyword"

        rate = 0.0
        if direct is None and config_manager.config.autoreply.enable:
            fk = (await get_group_config(env.scope)).autoreply
            if config_manager.config.autoreply.global_enable or fk:
                rate = wake_policy.current_rate(
                    config_manager.config.autoreply.probability, gkey
                )

        addressed_other = False
        with contextlib.suppress(Exception):
            raw_reply = getattr(env.raw, "reply", None)
            reply_uid = (
                raw_reply.sender.user_id
                if raw_reply is not None and getattr(raw_reply, "sender", None) is not None
                else None
            )
            at_other = any(
                uid and str(uid) != str(env.self_id) for uid in (env.mention_ids or ())
            )
            addressed_other = bool(
                reply_uid and str(reply_uid) != str(env.self_id)
            ) or at_other

        skip_wake = wake_policy.seen_in_wait(f"g{env.scope.id}", msg_id) or (
            wake_policy.silent_mode() and not await is_bot_admin(env)
        )
        reason = (
            None
            if skip_wake
            else wake_policy.decide_wake(
                gkey,
                ukey,
                msg_id,
                message_text,
                direct,
                rate,
                addressed_other=addressed_other,
            )
        )
        if reason:
            if reason not in wake_policy.DIRECT_REASONS:
                memory_data: MemorySchema = await get_memory(uni_id)
                memory_data.memory_json.time = time.time()
                await update_memory(memory_data)
            wake_policy.note_bot_reply(gkey)
            return True

        # 静默落库只受 context.enable 控制，与 autoreply 是否启用无关
        if not config_manager.config.context.enable:
            return False

        content = await synthesize_message(env.parts, bot)
        if msg_id:
            content += f"（消息id:{msg_id}）"

        actor = env.actor
        if not actor.role_known:
            port = registry.get_adapter(env.adapter) if env.adapter else None
            if port is None:
                port = registry.resolve_bot(bot)
            if port is not None:
                try:
                    actor = await port.resolve_role(bot, env.scope, actor)
                except Exception:
                    logger.warning(
                        f"获取群成员信息失败: {env.scope.id} {env.actor.user_id}"
                    )
        role = {
            "admin": "群管理员",
            "owner": "群主",
            "member": "普通成员",
        }.get(actor.role, "普通成员")
        with contextlib.suppress(Exception):
            if await is_bot_admin(env):
                role += "·机器人管理员"

        user_id = actor.user_id
        user_name = actor.nickname or ""
        if not config_manager.config.function.use_user_nickname:
            get_member_info = getattr(bot, "get_group_member_info", None)
            if (
                get_member_info is not None
                and env.scope.id.isdigit()
                and user_id.isdigit()
            ):
                with contextlib.suppress(Exception):
                    info = await get_member_info(
                        group_id=int(env.scope.id), user_id=int(user_id)
                    )
                    if isinstance(info, dict) and info.get("nickname"):
                        user_name = str(info["nickname"])

        # 图片只有在当前运行真的能把图交给模型时才采集，否则只留文本
        media_ids: list[str] = []
        image_notices: list[str] = []
        if await is_multimodal_enabled():
            from .handlers.chat.message import _build_image_contents
            from .utils.context_store import PlaceholderContent, TextContent

            try:
                raw_get_message = getattr(env.raw, "get_message", None)
                raw_message = raw_get_message() if callable(raw_get_message) else None
                parts = (
                    await _build_image_contents(
                        cast(Any, bot), cast(Any, raw_message), uni_id
                    )
                    if raw_message is not None
                    else []
                )
            except Exception as e:
                logger.opt(exception=e).warning("上下文图片采集失败，本次只记录文本")
            else:
                if raw_message is not None and hasattr(bot, "get_forward_msg"):
                    try:
                        from .utils.functions import (
                            forward_id_of,
                            forward_max_depth,
                            forward_node_content,
                            forward_nodes,
                        )

                        segs: list = []
                        max_depth = forward_max_depth()
                        seen_fwd: set[str] = set()
                        queue = [
                            (forward_id_of({"data": seg.data}), 1)
                            for seg in raw_message
                            if getattr(seg, "type", "") == "forward"
                        ]
                        while queue and len(seen_fwd) < 10 and len(segs) < 40:
                            fid, depth = queue.pop(0)
                            if not fid or fid in seen_fwd:
                                continue
                            seen_fwd.add(fid)
                            fw = await getattr(bot, "get_forward_msg")(id=fid)
                            for node in forward_nodes(fw)[:20]:
                                c = forward_node_content(node)
                                if isinstance(c, str):
                                    continue
                                for s in c:
                                    if not isinstance(s, dict):
                                        continue
                                    if s.get("type") in ("image", "mface"):
                                        segs.append(s)
                                    elif s.get("type") == "forward" and depth < max_depth:
                                        queue.append((forward_id_of(s), depth + 1))
                        if segs:
                            from nonebot.adapters.onebot.v11 import MessageSegment

                            extra = await _build_image_contents(
                                cast(Any, bot),
                                cast(
                                    Any,
                                    [
                                        MessageSegment(
                                            s["type"], dict(s.get("data") or {})
                                        )
                                        for s in segs
                                    ],
                                ),
                                uni_id,
                            )
                            parts.extend(extra)
                            if extra:
                                logger.info(
                                    f"转发内采集到 {len(extra)} 项图片内容（{len(seen_fwd)} 个转发）"
                                )
                    except Exception as e:
                        logger.opt(exception=e).warning("转发内图片采集失败")

                media_ids = [
                    item.media_id
                    for item in parts
                    if isinstance(item, PlaceholderContent)
                ]
                image_notices = [
                    item.text
                    for item in parts
                    if isinstance(item, TextContent) and item.text
                ]

        await append_context_record(
            uni_id=uni_id,
            user_id=user_id,
            nickname=user_name,
            role=role,
            content=format_msg_tagged(
                role,
                user_name,
                user_id,
                "\n".join([content, *image_notices]) if image_notices else content,
                time=format_current_datetime(),
            ),
            media_ids=media_ids,
        )
        return False


async def should_respond_with_usage_check(
    env: OptionalEnvelopeNBDep, bot: BaseBot
) -> bool:
    if env is None or env.kind != MESSAGE:
        return False
    if await should_respond_to_message(env, bot):
        private_env = (
            Envelope(
                kind=env.kind,
                scope=Scope(
                    platform=env.scope.platform,
                    kind=PRIVATE,
                    id=env.actor.user_id,
                ),
                actor=env.actor,
                self_id=env.self_id,
                adapter=env.adapter,
            )
            if env.is_group
            else None
        )
        if not await usage_enough(env) or (
            private_env is not None and not await usage_enough(private_env)
        ):
            if _is_to_me(env):
                with contextlib.suppress(Exception):
                    msg = random.choice(config_manager.config.usage_limit.limit_msg)
                    port = registry.get_adapter(env.adapter) if env.adapter else None
                    if port is None:
                        port = registry.resolve_bot(bot)
                    if port is not None:
                        await port.sender(bot, env.scope).send_text(msg)
                    elif isinstance(env.raw, BaseEvent):
                        await bot.send(env.raw, msg)
                    return False
            return False
        return True
    return False
