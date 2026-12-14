from __future__ import annotations

import asyncio
from datetime import timedelta

from .config_models import TargetRule
from .ecosystem import anchor
from .renderer import parse_summary_items
from .runtime import send_receipt, send_succeeded

MAX_DELIVERY_ATTEMPTS = 5
MAX_SETTLEMENT_ATTEMPTS = 8
SETTLEMENT_TTL = 24 * 3600
SETTLEMENT_CAPACITY = 512


def backoff(attempts):
    return min(3600, 60 * 2 ** min(6, attempts - 1))


class DeliveryMixin:
    def prune_deliveries(self):
        now = self.logical_now().timestamp()
        for name in ("share_retries", "summary_retries"):
            retries = self.store.data.get(name, {})
            for key, retry in list(retries.items()):
                if retry["expires_at"] <= now:
                    del retries[key]
                    self.store.mark_dirty()
        for key, draft in list(self.summary_drafts.items()):
            if draft["expires_at"] <= now:
                del self.summary_drafts[key]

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
            generation = self.generation
            targets = {
                f"target:{target.chat}": target
                for target in self.effective_targets()
                if target.mode != "insight"
            }
            targets.update({target.model_dump_json(): target for target in self.config.summary_targets})
            slots = list(self.summary_slots())
            limit = asyncio.Semaphore(3)

            async def deliver(name, target):
                for slot, deadline in slots:
                    key = f"{slot.date()}:{slot.hour}:{name}"
                    if key in self.store.data["summaries"] or not self.delivery_due("summary", key):
                        continue
                    async with limit:
                        remaining = deadline - self.logical_now().timestamp()
                        if generation != self.generation or not self.config.enabled or remaining <= 0:
                            continue
                        try:
                            async with asyncio.timeout(
                                min(remaining, 4 * self.config.generation_timeout_seconds + 30)
                            ):
                                await self.deliver_summary(target, slot, key, generation, deadline)
                        except Exception as exc:
                            if generation == self.generation and key not in self.store.data["summaries"]:
                                self.delivery_failed("summary", key, expires_at=deadline)
                                logger = getattr(getattr(self, "_ctx", None), "logger", None)
                                if logger:
                                    logger.warning("见闻定时总结未完成，原因 %s", type(exc).__name__)

            if slots:
                await asyncio.gather(*(deliver(name, target) for name, target in targets.items()))
            await self.store.flush()

    async def deliver_summary(self, target, slot, key, generation, deadline):
        if isinstance(target, TargetRule):
            platform, kind, value = anchor(target.chat)
            group = value if kind == "group" else ""
            user = value if kind == "private" else ""
        else:
            platform, group, user = target.platform, target.group_id, target.user_id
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
        as_of = min(self.logical_now(), slot + timedelta(hours=1, microseconds=-1))
        overview, sections, text = "", [], ""
        if isinstance(target, TargetRule):
            source = f"group:{platform}:{group}" if group else ""
            if "feed" not in draft:
                rows = [
                    row for row in self.today_items(as_of=as_of) if self.permits(row, (platform, kind, value))
                ]
                if rows:
                    draft["feed"] = await self.build_digest_sections(rows, target_group_source=source)
            if "feed" in draft:
                overview, feed_sections, text = draft["feed"]
                sections = list(feed_sections)
            if self.config.include_group_recap and slot.hour >= 15 and group:
                if "recap" not in draft:
                    draft["recap"] = await self.group_summary_structured(
                        stream, source_group=source, as_of=as_of
                    )
                items, recap = draft["recap"]
                if items:
                    sections.append({"title": "本群今日热聊回顾", "icon": "message_circle", "items": items})
                    text = "\n\n".join(filter(None, [text, f"【本群今日回顾】\n{recap}"]))[
                        : self.config.summary_max_chars
                    ]
        else:
            if "text" not in draft:
                draft["text"] = await self.summary(target.source, as_of=as_of)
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
        for key, payload in list(outbox.items()):
            if not isinstance(payload, dict) or not payload.get("receipt_id") or not payload.get("text"):
                del outbox[key]
                self.store.mark_dirty()
                continue
            if "expires_at" not in payload:
                payload["expires_at"] = now + SETTLEMENT_TTL
                self.store.mark_dirty()
            if payload["expires_at"] <= now or payload.get("attempts", 0) >= MAX_SETTLEMENT_ATTEMPTS:
                del outbox[key]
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
