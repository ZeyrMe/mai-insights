from __future__ import annotations

import asyncio
import math
from datetime import timedelta

from .config_models import SummaryTarget, TargetRule
from .ecosystem import anchor
from .renderer import parse_summary_items
from .runtime import PeerRejected, send_receipt, send_succeeded

MAX_DELIVERY_ATTEMPTS = 5
MAX_SETTLEMENT_ATTEMPTS = 8
SETTLEMENT_TTL = 24 * 3600
SETTLEMENT_CAPACITY = 512
EVENT_TEXT_LIMIT = 4000


def backoff(attempts):
    return min(3600, 60 * 2 ** min(6, attempts - 1))


def valid_timestamp(value):
    return type(value) is int or (type(value) is float and math.isfinite(value))


def summary_destination(target):
    if isinstance(target, TargetRule):
        return anchor(target.chat)
    return target.platform, "group" if target.group_id else "private", target.group_id or target.user_id


def canonical_summary_key(key):
    try:
        date, hour, name = key.split(":", 2)
        if name.startswith("target:"):
            destination = anchor(name.removeprefix("target:"))
        else:
            destination = summary_destination(SummaryTarget.model_validate_json(name))
        return f"{date}:{hour}:target:{':'.join(destination)}"
    except ValueError:
        return key


class DeliveryMixin:
    def prune_deliveries(self):
        now = self.logical_now().timestamp()
        for name in ("share_retries", "summary_retries"):
            retries = self.store.data.get(name, {})
            if not isinstance(retries, dict):
                self.store.data[name] = {}
                self.store.mark_dirty()
                continue
            for key, retry in list(retries.items()):
                if (
                    not isinstance(retry, dict)
                    or not valid_timestamp(retry.get("expires_at"))
                    or retry["expires_at"] <= now
                    or not valid_timestamp(retry.get("retry_at"))
                    or type(retry.get("attempts")) is not int
                    or retry["attempts"] < 0
                ):
                    del retries[key]
                    self.store.mark_dirty()
        for key, draft in list(self.summary_drafts.items()):
            if draft["expires_at"] <= now:
                del self.summary_drafts[key]

    def migrate_summary_keys(self):
        receipts = self.store.data["summaries"]
        retries = self.store.data.get("summary_retries", {})
        for old in list(receipts):
            key = canonical_summary_key(old)
            if old != key:
                receipts.setdefault(key, receipts.pop(old))
                self.store.mark_dirty()
        for old in list(retries):
            key = canonical_summary_key(old)
            if old != key or key in receipts:
                retry = retries.pop(old)
                if key not in receipts and retry["attempts"] > retries.get(key, {}).get("attempts", 0):
                    retries[key] = retry
                self.store.mark_dirty()

    def delivery_due(self, kind, key):
        retry = self.store.data.get(f"{kind}_retries", {}).get(key)
        now = self.logical_now().timestamp()
        return (
            not retry
            or retry["expires_at"] <= now
            or (retry["attempts"] < MAX_DELIVERY_ATTEMPTS and retry["retry_at"] <= now)
        )

    def delivery_failed(self, kind, key, *, expires_at=None):
        now = self.logical_now()
        if expires_at is None:
            expires_at = (
                (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
            )
        count = f"{kind}_failures"
        self.store.data[count] = self.store.data.get(count, 0) + 1
        retries = self.store.data.setdefault(f"{kind}_retries", {})
        retry = retries.get(key, {})
        attempts = 1 + (retry["attempts"] if retry.get("expires_at", 0) > now.timestamp() else 0)
        retries[key] = {
            "attempts": attempts,
            "retry_at": now.timestamp() + backoff(attempts),
            "expires_at": expires_at,
        }
        if kind == "summary" and attempts >= MAX_DELIVERY_ATTEMPTS:
            self.summary_drafts.pop(key, None)
        self.store.mark_dirty()

    def summary_slots(self):
        now = self.logical_now()
        window = self.config.summary_max_delay_minutes * 60
        for date in (now - timedelta(days=1), now):
            for hour in sorted(set(self.config.summary_hours)):
                slot = date.replace(hour=hour, minute=0, second=0, microsecond=0)
                if 0 <= now.timestamp() - slot.timestamp() < window:
                    yield slot, slot.timestamp() + window

    async def scheduled_summaries(self):
        if self.summary_lock.locked() or not self.config.enabled:
            return
        async with self.summary_lock:
            self.prune_deliveries()
            self.migrate_summary_keys()
            generation = self.generation
            targets = {}
            for target in self.config.summary_targets:
                if target.group_id or target.user_id:
                    targets.setdefault(summary_destination(target), target)
            for target in self.effective_targets():
                destination = summary_destination(target)
                if target.mode == "insight":
                    targets.pop(destination, None)
                else:
                    targets[destination] = target
            slots = list(self.summary_slots())
            limit = asyncio.Semaphore(3)

            async def deliver(destination, target):
                for slot, deadline in slots:
                    key = f"{slot.date()}:{slot.hour}:target:{':'.join(destination)}"
                    if key in self.store.data["summaries"] or not self.delivery_due("summary", key):
                        continue
                    async with limit:
                        remaining = deadline - self.logical_now().timestamp()
                        if generation != self.generation or not self.config.enabled or remaining <= 0:
                            continue
                        try:
                            async with asyncio.timeout(remaining):
                                await self.deliver_summary(target, slot, key, generation, deadline)
                        except Exception as exc:
                            if generation == self.generation and key not in self.store.data["summaries"]:
                                self.delivery_failed("summary", key, expires_at=deadline)
                                logger = getattr(getattr(self, "_ctx", None), "logger", None)
                                if logger:
                                    logger.warning("见闻定时总结未完成，原因 %s", type(exc).__name__)

            if slots:
                await asyncio.gather(
                    *(deliver(destination, target) for destination, target in targets.items())
                )
            await self.store.flush()

    async def deliver_summary(self, target, slot, key, generation, deadline):
        platform, kind, value = summary_destination(target)
        group = value if kind == "group" else ""
        user = value if kind == "private" else ""
        if (group and self.observation(platform, group)) or not await self.target_in_scope(
            platform, group, user
        ):
            self.summary_drafts.pop(key, None)
            return
        async with asyncio.timeout(self.config.network_timeout_seconds):
            stream = await self.resolve_stream(platform, group_id=group, user_id=user)
        if generation != self.generation or not self.config.enabled:
            return
        if not stream:
            raise ValueError("找不到总结目标")
        draft = self.summary_drafts.get(key)
        if not draft or draft["stream"] != stream:
            draft = self.summary_drafts[key] = {"expires_at": deadline, "stream": stream}
        stages = draft.setdefault("stages", {})
        as_of = min(self.logical_now(), slot + timedelta(hours=1, microseconds=-1))
        overview, sections, text = "", [], ""
        if isinstance(target, TargetRule):
            source = f"group:{platform}:{group}" if group else ""
            if "feed" not in draft:
                rows = [
                    row
                    for row in self.today_items(as_of=as_of)
                    if row["source"] != source and self.permits(row, (platform, kind, value))
                ]
                if rows:
                    feed = await self.build_digest_sections(rows, target_group_source=source, stages=stages)
                    if not feed[1] and not feed[2].strip():
                        raise ValueError("资讯总结没有生成可发送内容")
                    draft["feed"] = feed
            if "feed" in draft:
                overview, feed_sections, text = draft["feed"]
                sections = list(feed_sections)
            if self.config.include_group_recap and slot.hour >= 15 and group:
                if "recap" not in draft:
                    draft["recap"] = await self.group_summary_structured(
                        stream, source_group=source, as_of=as_of, stages=stages
                    )
                items, recap = draft["recap"]
                if items:
                    sections.append({"title": "本群今日热聊回顾", "icon": "message_circle", "items": items})
                    text = "\n\n".join(filter(None, [text, f"【本群今日回顾】\n{recap}"]))[
                        : self.config.summary_max_chars
                    ]
        else:
            if "text" not in draft:
                text = await self.summary(target.source, as_of=as_of, stages=stages, skip_empty=True)
                if text is None:
                    self.summary_drafts.pop(key, None)
                    return
                if not text.strip():
                    raise ValueError("总结没有生成可发送内容")
                draft["text"] = text
            text = draft["text"]
            sections = [{"title": "要点整理", "icon": "flame", "items": parse_summary_items(text)}]
        if (not sections and not text) or generation != self.generation or not self.config.enabled:
            self.summary_drafts.pop(key, None)
            return
        if not await self.target_in_scope(platform, group, user, stream) or (
            group and self.observation(platform, group)
        ):
            self.summary_drafts.pop(key, None)
            return
        if self.logical_now().timestamp() >= deadline or generation != self.generation:
            return
        morning = slot.hour < 12
        title = "早报" if morning else "晚报"
        response = await self.send_card_or_text(
            stream,
            deadline=deadline,
            title=title,
            badge=slot.strftime("%H:00"),
            date_label=slot.strftime("%Y-%m-%d %H:%M"),
            overview=overview,
            sections=sections,
            fallback_text=text,
            footer_note=f"{slot.date()} · {title}",
            accent="#B45309" if morning else "#1E3A5F",
            head_icon="sun" if morning else "moon",
        )
        if not send_succeeded(response):
            raise RuntimeError("总结未送达")
        self.store.data["summaries"][key] = send_receipt(response, key)
        self.store.data.get("summary_retries", {}).pop(key, None)
        self.summary_drafts.pop(key, None)
        await self.store.commit()

    def prune_outbox(self):
        now = self.logical_now().timestamp()
        outbox = self.store.data.setdefault("outbox", {})
        if not isinstance(outbox, dict):
            self.store.data["outbox"] = {}
            self.store.mark_dirty()
            return self.store.data["outbox"]
        for key, payload in list(outbox.items()):
            if (
                not isinstance(payload, dict)
                or not all(
                    isinstance(value, str) and value.strip()
                    for value in (key, payload.get("receipt_id"), payload.get("text"))
                )
                or type(payload.get("attempts", 0)) is not int
                or not 0 <= payload.get("attempts", 0) < MAX_SETTLEMENT_ATTEMPTS
                or not valid_timestamp(payload.get("retry_at", 0))
                or not valid_timestamp(payload.get("expires_at", now + SETTLEMENT_TTL))
                or payload.get("expires_at", now + SETTLEMENT_TTL) <= now
                or not isinstance(payload.get("settled", False), bool)
            ):
                del outbox[key]
                self.store.mark_dirty()
                continue
            if "expires_at" not in payload:
                payload["expires_at"] = now + SETTLEMENT_TTL
                self.store.mark_dirty()
            if len(payload["text"]) > EVENT_TEXT_LIMIT:
                payload["text"] = payload["text"].strip()[:EVENT_TEXT_LIMIT]
                self.store.mark_dirty()
        while len(outbox) > SETTLEMENT_CAPACITY:
            del outbox[next(iter(outbox))]
            self.store.mark_dirty()
        return outbox

    async def flush_outbox(self):
        async with self.outbox_lock:
            outbox = self.prune_outbox()
            now = self.logical_now().timestamp()
            due = [key for key, row in outbox.items() if row.get("retry_at", 0) <= now]
            for key in due[:20]:
                payload = outbox.get(key)
                if not payload or payload["expires_at"] <= self.logical_now().timestamp():
                    continue
                try:
                    if not payload.get("settled"):
                        await self.call(
                            "zeyr.mai-day.settle_share",
                            lease_id=key,
                            sent=True,
                            receipt_id=payload["receipt_id"],
                        )
                        payload["settled"] = True
                        self.store.mark_dirty()
                    await self.call(
                        "zeyr.mai-day.append_dynamic_event",
                        text=payload["text"],
                        source="mai-insights",
                        event_id=f"insight:{key}",
                    )
                except PeerRejected:
                    outbox.pop(key, None)
                except Exception:
                    attempts = payload.get("attempts", 0) + 1
                    payload.update(
                        attempts=attempts, retry_at=self.logical_now().timestamp() + backoff(attempts)
                    )
                    if attempts >= MAX_SETTLEMENT_ATTEMPTS:
                        outbox.pop(key, None)
                else:
                    outbox.pop(key, None)
                self.store.mark_dirty()
            await self.store.flush()
