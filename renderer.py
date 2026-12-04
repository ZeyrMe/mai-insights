from __future__ import annotations

import re
from html import escape


def _inline_md(raw_text: str) -> str:
    escaped = escape(raw_text or "")
    code_stash: list[str] = []

    def _stash(match):
        code_stash.append(f"<code>{match.group(1)}</code>")
        return f"\x00C{len(code_stash) - 1}\x00"

    text = re.sub(r"`([^`\n]+)`", _stash, escaped)
    text = re.sub(r"!\[([^\]]*)\]\((https?://[^)\s]+)\)", r"<span class='link-txt'>[图片: \1]</span>", text)
    text = re.sub(r"\[([^\]]+)\]\((https?://[^)\s]+)\)", r"<span class='link-txt'>\1</span>", text)
    text = re.sub(r"~~([^~\n]+)~~", r"<del>\1</del>", text)
    text = re.sub(r"\*\*([^*\n]+)\*\*", r"<strong>\1</strong>", text)
    text = re.sub(r"__([^_\n]+)__", r"<strong>\1</strong>", text)
    text = re.sub(r"(?<!\*)\*([^*\n]+)\*(?!\*)", r"<em>\1</em>", text)
    text = re.sub(r"(?<!\w)_([^_\n]+)_(?!\w)", r"<em>\1</em>", text)
    text = text.replace("**", "")
    for idx, snippet in enumerate(code_stash):
        text = text.replace(f"\x00C{idx}\x00", snippet)
    return text.replace("\n", "<br>")


def parse_summary_items(raw_text: str) -> list[dict]:
    """Parse LLM bulleted or plain summary text into clean structured rows without splitting continuations."""
    lines = [line.strip() for line in (raw_text or "").splitlines() if line.strip()]
    items: list[dict] = []
    for line in lines:
        has_marker = bool(re.match(r"^(?:[-*•]+|\d+[.)、])\s+", line))
        cleaned = re.sub(r"^(?:[-*•]+|\d+[.)、])\s*", "", line).strip()
        cleaned = re.sub(r"^#{1,4}\s+", "", cleaned).strip()
        if not cleaned:
            continue
        if "：" in cleaned and len(cleaned.split("：", 1)[0]) <= 36:
            head, tail = cleaned.split("：", 1)
            clean_head = head.replace("**", "").strip(" *`：:")
            items.append({"title": clean_head, "body": tail.strip()})
        elif ": " in cleaned and len(cleaned.split(": ", 1)[0]) <= 40:
            head, tail = cleaned.split(": ", 1)
            clean_head = head.replace("**", "").strip(" *`：:")
            items.append({"title": clean_head, "body": tail.strip()})
        elif items and not has_marker:
            prev_body = items[-1].get("body") or ""
            items[-1]["body"] = f"{prev_body}\n{cleaned}".strip() if prev_body else cleaned
        else:
            items.append({"title": "", "body": cleaned})
    if not items and (raw_text or "").strip():
        items.append({"title": "", "body": raw_text.strip()})
    return items


def _resolve_theme(head_icon: str, accent: str) -> dict[str, str]:
    is_morning = head_icon == "sun" or accent.lower() in {"#d97706", "#b45309"}
    if is_morning:
        return {
            "page_bg": "#FAF8F4",
            "band": "#F3EFE6",
            "ink": "#1C1917",
            "muted": "#44403C",
            "subtle": "#8C857B",
            "hairline": "#E5DFD3",
            "accent": "#B45309",
        }
    return {
        "page_bg": "#F8F9FB",
        "band": "#EEF1F6",
        "ink": "#14181F",
        "muted": "#424B5A",
        "subtle": "#7C8594",
        "hairline": "#DFE4EC",
        "accent": accent if accent and accent.lower() != "#2563eb" else "#1E3A5F",
    }


def render_digest_card(
    *,
    title: str,
    badge: str = "",
    date_label: str = "",
    overview: str = "",
    sections: list[dict] | None = None,
    footer_note: str = "",
    accent: str = "#1E3A5F",
    head_icon: str = "newspaper",
) -> str:
    """Render a broadsheet-inspired editorial mobile card for daily digests and summaries."""
    theme = _resolve_theme(head_icon, accent)
    sections = [sec for sec in (sections or []) if sec and sec.get("items")]

    badge_html = f"<span class='mast-badge'>{escape(badge)}</span>" if badge else ""
    date_html = f"<span class='mast-date'>{escape(date_label)}</span>" if date_label else ""
    header_html = (
        "<header class='mast'>"
        "<div class='mast-meta'>"
        "<span class='mast-brand'>MAI INSIGHTS · 麦麦见闻</span>"
        f"{date_html}"
        "</div>"
        "<div class='mast-rule'></div>"
        "<div class='mast-hero'>"
        f"<h1 class='mast-title'>{escape(title)}</h1>"
        f"{badge_html}"
        "</div>"
        "</header>"
    )

    overview_html = ""
    if overview.strip():
        overview_html = (
            "<section class='overview-band'>"
            "<div class='overview-kicker'>今日导读</div>"
            f"<p class='overview-text'>{_inline_md(overview.strip())}</p>"
            "</section>"
        )

    sections_html: list[str] = []
    for sec in sections:
        sec_title = str(sec.get("title") or "要点整理")
        rows_html: list[str] = []
        for idx, item in enumerate(sec["items"], 1):
            item_title = str(item.get("title") or "").strip()
            item_body = str(item.get("body") or "").strip()
            title_line = f"<div class='item-title'>{_inline_md(item_title)}</div>" if item_title else ""
            body_line = f"<p class='item-body'>{_inline_md(item_body)}</p>" if item_body else ""
            rows_html.append(
                "<div class='item-row'>"
                f"<div class='item-num'>{idx:02d}</div>"
                f"<div class='item-main'>{title_line}{body_line}</div>"
                "</div>"
            )
        sections_html.append(
            "<section class='band-sec'>"
            "<div class='sec-head'>"
            "<span class='sec-mark'></span>"
            f"<span class='sec-title'>{escape(sec_title)}</span>"
            "<span class='sec-rule'></span>"
            f"<span class='sec-count'>{len(sec['items'])} 条</span>"
            "</div>"
            f"<div class='item-list'>{''.join(rows_html)}</div>"
            "</section>"
        )

    foot_note = escape(footer_note or "每日精选")
    footer_html = (
        "<footer class='sheet-foot'>"
        "<span class='foot-left'>麦麦见闻</span>"
        f"<span class='foot-right'>{foot_note}</span>"
        "</footer>"
    )

    css = (
        f":root{{--accent:{theme['accent']};--page-bg:{theme['page_bg']};--band:{theme['band']};"
        f"--ink:{theme['ink']};--muted:{theme['muted']};--subtle:{theme['subtle']};"
        f"--hairline:{theme['hairline']};"
        "--font:-apple-system,BlinkMacSystemFont,'PingFang SC','Hiragino Sans GB','WenQuanYi Zen Hei','Microsoft YaHei',sans-serif;}"
        "*{box-sizing:border-box}"
        "html,body{margin:0;padding:0;width:680px;background:var(--page-bg);color:var(--ink);font-family:var(--font);-webkit-font-smoothing:antialiased;line-height:1.72}"
        ".sheet{width:100%;background:var(--page-bg);overflow:hidden}"
        ".mast{padding:24px 28px 18px}"
        ".mast-meta{display:flex;align-items:baseline;justify-content:space-between;gap:12px}"
        ".mast-brand{font-size:11.5px;font-weight:700;letter-spacing:0.12em;color:var(--subtle);text-transform:uppercase}"
        ".mast-date{font-size:12px;font-weight:500;color:var(--subtle);font-variant-numeric:tabular-nums}"
        ".mast-rule{border-top:2px solid var(--ink);border-bottom:1px solid var(--hairline);height:5px;margin:12px 0 16px}"
        ".mast-hero{display:flex;align-items:center;justify-content:space-between;gap:12px}"
        ".mast-title{margin:0;font-size:32px;font-weight:800;letter-spacing:-0.02em;line-height:1.15;color:var(--ink)}"
        ".mast-badge{padding:4px 12px;border:1px solid var(--accent);border-radius:3px;color:var(--accent);font-size:12.5px;font-weight:700;letter-spacing:0.04em;font-variant-numeric:tabular-nums;flex-shrink:0}"
        ".overview-band{padding:16px 28px;background:var(--band);border-top:1px solid var(--hairline);border-bottom:1px solid var(--hairline)}"
        ".overview-kicker{font-size:11.5px;font-weight:700;letter-spacing:0.12em;color:var(--accent);margin-bottom:6px}"
        ".overview-text{margin:0;font-size:14.5px;line-height:1.78;color:var(--ink)}"
        ".band-sec{padding:22px 28px 6px}"
        ".mast+.band-sec{border-top:1px solid var(--hairline)}"
        ".sec-head{display:flex;align-items:center;gap:9px;margin-bottom:6px}"
        ".sec-mark{width:3px;height:15px;background:var(--accent);border-radius:0;flex-shrink:0}"
        ".sec-title{font-size:16px;font-weight:800;color:var(--ink);letter-spacing:0.01em;flex-shrink:0}"
        ".sec-rule{flex:1;height:1px;background:var(--hairline)}"
        ".sec-count{font-size:12px;color:var(--subtle);font-weight:600;font-variant-numeric:tabular-nums;flex-shrink:0}"
        ".item-row{display:grid;grid-template-columns:28px 1fr;column-gap:12px;padding:18px 0;border-bottom:1px solid var(--hairline)}"
        ".item-row:last-child{border-bottom:none}"
        ".item-num{font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-size:13px;font-weight:700;color:var(--accent);opacity:0.78;padding-top:2px;font-variant-numeric:tabular-nums}"
        ".item-main{min-width:0}"
        ".item-title{font-size:15.5px;font-weight:700;line-height:1.48;color:var(--ink);margin-bottom:6px;word-break:break-word}"
        ".item-body{margin:0;font-size:14px;line-height:1.78;color:var(--muted);word-break:break-word}"
        ".item-body code,.item-title code,.overview-text code{padding:1px 5px;border-radius:3px;background:var(--band);font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-size:12.5px}"
        ".link-txt{color:var(--accent)}"
        ".sheet-foot{display:flex;align-items:center;justify-content:space-between;padding:15px 28px;margin-top:10px;border-top:1px solid var(--hairline);background:var(--band);font-size:12px;color:var(--subtle)}"
        ".foot-left{font-weight:700;color:var(--muted)}"
    )

    return (
        "<!doctype html><html lang='zh-CN'><head><meta charset='utf-8'>"
        f"<style>{css}</style></head><body>"
        f"<article class='sheet'>{header_html}{overview_html}{''.join(sections_html)}{footer_html}</article>"
        "</body></html>"
    )
