#!/usr/bin/env python3
"""
DouyinNightWatch Report Harvester & Site Builder (apply_reports.py)
===================================================================
1. Decodes incoming report JSON(s) from Google Apps Script repository_dispatch.
2. Enforces zero-secret guard before writing anything to git.
3. Updates data/queue.json (status: ready -> done) and writes Markdown under reports/.
4. Compiles data/site_data.js for the Douyin Reading Room (index.html).
"""

from __future__ import annotations

import argparse
import base64
import datetime as dt
import gzip
import json
import re
from pathlib import Path
from typing import Any

SECRET_RE = re.compile(
    r"(ghp_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|gho_[A-Za-z0-9]{20,}|AIza[0-9A-Za-z\-_]{30,}|sessionid=[A-Za-z0-9%]{16,}|odin_tt=[A-Za-z0-9%]{16,})"
)


def now_iso() -> str:
    tz = dt.timezone(dt.timedelta(hours=8))
    return dt.datetime.now(tz).isoformat(timespec="seconds")


def assert_no_secrets(text: str, label: str = "payload"):
    if SECRET_RE.search(text or ""):
        raise ValueError(f"[security] Secret-like token detected in {label}; aborting commit!")


def render_markdown_report(rep: dict[str, Any]) -> str:
    title = rep.get("title") or rep.get("aweme_id") or rep.get("job_id", "未命名作品")
    aid = rep.get("aweme_id", "")
    owner = rep.get("owner", "jadespart")
    kind = rep.get("kind", "video")
    url = rep.get("url") or (f"https://www.douyin.com/{'note' if kind == 'images' else 'video'}/{aid}" if aid else "")
    lines = [
        f"# {title}",
        "",
        f"- **作品ID**：`{aid}` | **作者**：{owner} | **类型**：{kind} | **分析时间**：{rep.get('analyzed_at', now_iso())}",
        f"- **原链接**：{url}",
        f"- **任务编号**：`{rep.get('job_id', '')}`",
        "",
        "## 一句话核心结论",
        "",
        rep.get("one_liner") or rep.get("summary") or "（无摘要）",
        "",
    ]

    takeaways = rep.get("key_takeaways") or []
    if takeaways:
        lines.extend(["## 核心剧情与线索要点", ""])
        for idx, t in enumerate(takeaways, 1):
            lines.append(f"{idx}. {t}")
        lines.append("")

    transcripts = rep.get("transcript_snippets") or []
    if transcripts:
        lines.extend(["## 聊天记录 / 屏幕文本 / 表格逐字转录", ""])
        for t in transcripts:
            lines.append(f"- {t}")
        lines.append("")

    mojibake = rep.get("mojibake_decoded") or []
    if mojibake:
        lines.extend(["## 乱码 / 暗语与解码推演", ""])
        for m in mojibake:
            lines.append(f"- {m}")
        lines.append("")

    entities = rep.get("clues_and_entities") or []
    if entities:
        lines.extend(["## 人物状态与关键日期节点", ""])
        for e in entities:
            lines.append(f"- {e}")
        lines.append("")

    timeline = rep.get("timeline_notes") or []
    if timeline:
        lines.extend(["## 时间轴逐段拆解", ""])
        for node in timeline:
            if isinstance(node, dict):
                ts = str(node.get("timestamp") or node.get("time") or "00:00")
                topic = str(node.get("topic") or node.get("heading") or "")
                detail = str(node.get("detail") or node.get("content") or "")
                visual = str(node.get("visual_evidence") or node.get("screen_detail") or "")
                head = f"**{topic}**：" if topic else ""
                lines.append(f"- `{ts}` {head}{detail}")
                if visual:
                    lines.append(f"  - *画面/文字细节*：{visual}")
            else:
                lines.append(f"- {node}")
        lines.append("")

    visuals = rep.get("visual_board_details") or []
    if visuals:
        lines.extend(["## 关键画面 / 闪帧 / 音效细节", ""])
        for v in visuals:
            lines.append(f"- {v}")
        lines.append("")

    deep_analysis = rep.get("deep_analysis") or ""
    if deep_analysis:
        lines.extend(["## 跨集逻辑推演与伏笔关联", "", deep_analysis, ""])

    caveats = rep.get("blindspots_or_risks") or []
    if caveats:
        lines.extend(["## 悬而未决与待核验点", ""])
        for c in caveats:
            lines.append(f"- {c}")
        lines.append("")

    return "\n".join(lines).strip() + "\n"


def compile_site_data(queue_data: dict[str, Any], bundle_data: dict[str, Any], out_js: Path):
    payload = {
        "generatedAt": now_iso(),
        "queue": queue_data,
        "reports": bundle_data.get("reports", []),
        "batchSummaries": bundle_data.get("batchSummaries", []),
    }
    raw = json.dumps(payload, ensure_ascii=False, indent=2)
    assert_no_secrets(raw, "site_data.js")
    out_js.parent.mkdir(parents=True, exist_ok=True)
    out_js.write_text(f"window.DOUYIN_NIGHTWATCH_DATA = {raw};\n", encoding="utf-8")


def main():
    parser = argparse.ArgumentParser(description="Apply Gemini Task Douyin reports & rebuild PWA data")
    parser.add_argument("--payload-gz-b64", default="")
    parser.add_argument("--payload-file", default="")
    parser.add_argument("--queue-file", default="data/queue.json")
    parser.add_argument("--bundle-file", default="data/reports_bundle.json")
    parser.add_argument("--reports-dir", default="reports")
    parser.add_argument("--site-js", default="data/site_data.js")
    parser.add_argument("--cleanup-out", default="/tmp/cleanup_assets.txt")
    parser.add_argument("--rebuild-only", action="store_true")
    args = parser.parse_args()

    queue_path = Path(args.queue_file)
    bundle_path = Path(args.bundle_file)
    reports_dir = Path(args.reports_dir)
    reports_dir.mkdir(parents=True, exist_ok=True)

    queue_data = json.loads(queue_path.read_text(encoding="utf-8")) if queue_path.exists() else {"updatedAt": now_iso(), "batches": [], "items": []}
    bundle_data = json.loads(bundle_path.read_text(encoding="utf-8")) if bundle_path.exists() else {"updatedAt": now_iso(), "reports": [], "batchSummaries": []}

    incoming_list: list[dict[str, Any]] = []
    if not args.rebuild_only:
        raw_json = ""
        if args.payload_gz_b64.strip():
            raw_bytes = gzip.decompress(base64.b64decode(args.payload_gz_b64.strip()))
            raw_json = raw_bytes.decode("utf-8")
        elif args.payload_file.strip() and Path(args.payload_file).exists():
            raw_json = Path(args.payload_file).read_text(encoding="utf-8")

        if raw_json:
            assert_no_secrets(raw_json, "incoming_report")
            parsed = json.loads(raw_json)
            if isinstance(parsed, dict) and "items" in parsed and isinstance(parsed["items"], list):
                incoming_list = parsed["items"]
            elif isinstance(parsed, list):
                incoming_list = parsed
            elif isinstance(parsed, dict):
                incoming_list = [parsed]

    cleanup_assets: list[str] = []
    existing_by_job = {r.get("job_id"): idx for idx, r in enumerate(bundle_data.get("reports", [])) if r.get("job_id")}
    queue_by_job = {it.get("job_id"): it for it in queue_data.get("items", []) if it.get("job_id")}

    for entry in incoming_list:
        kind = entry.get("kind") or ("batch_summary" if entry.get("batch_id") and not entry.get("job_id") else "video_report")
        if kind == "batch_summary":
            bid = entry.get("batch_id", f"batch_{int(dt.datetime.now().timestamp())}")
            entry["analyzed_at"] = entry.get("analyzed_at") or now_iso()
            summaries = [s for s in bundle_data.get("batchSummaries", []) if s.get("batch_id") != bid]
            summaries.insert(0, entry)
            bundle_data["batchSummaries"] = summaries
            md_file = reports_dir / f"SUMMARY_{bid}.md"
            md_lines = [
                f"# {entry.get('title') or ('全系列跨集总评 ' + bid)}",
                "",
                f"- **批次编号**：`{bid}` | **生成时间**：{entry['analyzed_at']}",
                "",
                "## 核心总论",
                "",
                entry.get("one_liner") or "",
                "",
                "## 跨集完整时间线与真相推演",
                "",
                entry.get("synthesis") or entry.get("summary") or "",
                "",
            ]
            for sec_item in (entry.get("common_patterns") or []):
                md_lines.append(f"- {sec_item}")
            if entry.get("character_states"):
                md_lines.extend(["", "## 人物状态与关系总表", ""])
                for cs in entry["character_states"]:
                    md_lines.append(f"- {cs}")
            md_file.write_text("\n".join(md_lines).strip() + "\n", encoding="utf-8")
            continue

        job_id = str(entry.get("job_id") or "").strip()
        q_item = queue_by_job.get(job_id)
        if not q_item and entry.get("aweme_id"):
            for cand in queue_data.get("items", []):
                if cand.get("aweme_id") == entry.get("aweme_id"):
                    q_item = cand
                    job_id = cand["job_id"]
                    entry["job_id"] = job_id
                    break
        if not job_id:
            continue

        if q_item:
            entry.setdefault("aweme_id", q_item.get("aweme_id", ""))
            entry.setdefault("order", q_item.get("order", 0))
            entry.setdefault("kind", q_item.get("kind", "video"))
            entry.setdefault("title", q_item.get("title", ""))
            entry.setdefault("owner", q_item.get("owner", ""))
            entry.setdefault("url", q_item.get("url", ""))
            entry.setdefault("duration_sec", q_item.get("duration_sec", 0))
            entry.setdefault("batch_id", q_item.get("batch_id", ""))
            q_item["status"] = "done"
            q_item["completed_at"] = now_iso()

        entry["analyzed_at"] = entry.get("analyzed_at") or now_iso()
        md_text = render_markdown_report(entry)
        assert_no_secrets(md_text, f"report_{job_id}")
        md_path = reports_dir / f"{job_id}.md"
        md_path.write_text(md_text, encoding="utf-8")
        entry["report_md"] = f"reports/{job_id}.md"

        if job_id in existing_by_job:
            bundle_data["reports"][existing_by_job[job_id]] = entry
        else:
            bundle_data.setdefault("reports", []).append(entry)
            existing_by_job[job_id] = len(bundle_data["reports"]) - 1

    bundle_data.setdefault("reports", []).sort(key=lambda r: (int(r.get("order") or 0), str(r.get("analyzed_at") or "")))
    queue_data["updatedAt"] = now_iso()
    queue_data["ready_count"] = sum(1 for it in queue_data.get("items", []) if it.get("status") == "ready")
    queue_data["done_count"] = sum(1 for it in queue_data.get("items", []) if it.get("status") == "done")
    bundle_data["updatedAt"] = now_iso()

    queue_path.parent.mkdir(parents=True, exist_ok=True)
    bundle_path.parent.mkdir(parents=True, exist_ok=True)
    queue_path.write_text(json.dumps(queue_data, ensure_ascii=False, indent=2), encoding="utf-8")
    bundle_path.write_text(json.dumps(bundle_data, ensure_ascii=False, indent=2), encoding="utf-8")
    compile_site_data(queue_data, bundle_data, Path(args.site_js))

    if args.cleanup_out:
        Path(args.cleanup_out).write_text("\n".join(cleanup_assets), encoding="utf-8")
    print(f"[apply_reports] Processed {len(incoming_list)} incoming report(s). Ready={queue_data['ready_count']} Done={queue_data['done_count']}")


if __name__ == "__main__":
    main()
