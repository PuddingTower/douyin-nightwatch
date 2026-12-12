#!/usr/bin/env python3
"""
DouyinNightWatch Cloud Packer (douyin_packer.py)
================================================
Runs in GitHub Actions (zero local media upload traffic, zero Douyin cookies):
1. Reads a pre-extracted public-CDN manifest (videos + image carousels + top comments).
2. Downloads highest-resolution watermark-free H.264 streams directly from ByteDance CDN
   (remuxed via `-c copy -movflags +faststart` with ZERO frame dropping or blur!).
3. When a higher-res stream (e.g. 1920x1440) is available, extracts up to 36 crisp
   scene-change / high-text keyframes from it at full native resolution.
4. Handles image carousels (aweme_type=68): archives all original full-res images AND
   builds a mixed-aspect-ratio safe H.264 slideshow MP4 with original background music.
5. Updates data/queue.json in chronological episode order ready for Gemini Task.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import datetime as dt
import json
import re
import shutil
import subprocess
import tarfile
import tempfile
from pathlib import Path
from typing import Any

import numpy as np
import requests
from PIL import Image

CHROME_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


def now_iso() -> str:
    tz = dt.timezone(dt.timedelta(hours=8))
    return dt.datetime.now(tz).isoformat(timespec="seconds")


def clean_episode_title(desc: str, seq: int, kind: str, img_count: int = 0) -> str:
    raw = (desc or "").strip()
    # Strip trailing hashtags for cleaner display title, keep full desc in meta
    no_tags = re.sub(r"(?:\s*#[^\s#]+)+", "", raw).strip()
    first_line = no_tags.splitlines()[0].strip() if no_tags else raw[:60]
    first_line = re.sub(r"[；;]+$", "", first_line).strip()
    prefix = f"[#{seq:02d}]"
    if kind == "images":
        suffix = f"（图文{img_count}P）" if img_count else "（图文）"
        return f"{prefix} {first_line[:68]}{suffix}"
    return f"{prefix} {first_line[:76]}"


def download_from_candidates(
    s: requests.Session,
    urls: list[str],
    dest: Path,
    min_bytes: int = 4096,
    expect_mp4: bool = False,
) -> bool:
    headers = {
        "User-Agent": CHROME_UA,
        "Referer": "https://www.douyin.com/",
        "Origin": "https://www.douyin.com",
    }
    for idx, url in enumerate(urls or []):
        if not url:
            continue
        try:
            with s.get(url, headers=headers, stream=True, timeout=(10, 45), allow_redirects=True) as r:
                if r.status_code not in (200, 206):
                    print(f"  [cdn {idx+1}/{len(urls)}] HTTP {r.status_code}")
                    continue
                total = 0
                head = b""
                with open(dest, "wb") as f:
                    for chunk in r.iter_content(chunk_size=262144):
                        if chunk:
                            if len(head) < 32:
                                head += chunk[: 32 - len(head)]
                            f.write(chunk)
                            total += len(chunk)
                if total < min_bytes:
                    print(f"  [cdn {idx+1}] too small ({total}B)")
                    continue
                if expect_mp4 and b"ftyp" not in head[:16]:
                    print(f"  [cdn {idx+1}] not valid MP4 header: {head[:16]!r}")
                    continue
                print(f"  [cdn ok] {dest.name} -> {total / (1024*1024):.2f} MB")
                return True
        except Exception as exc:
            print(f"  [cdn {idx+1}] err: {exc}")
    return False


def extract_scene_keyframes(video_path: Path, out_dir: Path, max_frames: int = 36) -> list[Path]:
    """
    Samples 1 frame every 3 seconds at FULL native resolution (e.g. 1920x1440 / 1440x1080),
    keeps visually distinct screens (chat updates, tables, BBS posts, notices) so no
    dense text clue is missed.
    """
    sample_dir = out_dir / "_raw_samples"
    sample_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [
            "ffmpeg", "-hide_banner", "-loglevel", "error",
            "-i", str(video_path),
            "-vf", "fps=1/3",
            "-q:v", "2",
            str(sample_dir / "sample_%04d.jpg"),
        ],
        check=False,
    )
    samples = sorted(sample_dir.glob("sample_*.jpg"))
    candidates = []
    for idx, sp in enumerate(samples):
        try:
            im = Image.open(sp).convert("RGB")
            thumb = im.resize((320, 240))
            arr = np.asarray(thumb, dtype=np.float32)
            if arr.mean() < 4.0:
                continue
            edges = float(np.abs(np.diff(arr, axis=1)).mean() + np.abs(np.diff(arr, axis=0)).mean())
            contrast = float(arr.std())
            score = edges * 1.5 + contrast * 0.5
            t_sec = idx * 3
            candidates.append((score, t_sec, sp, arr))
        except Exception:
            continue

    # Chronological scene-change deduplication first (guarantees timeline coverage)
    picked = []
    for item in candidates:
        if not picked or float(np.abs(item[3] - picked[-1][3]).mean()) >= 5.5:
            picked.append(item)

    # If still more than max_frames, keep top scored distinct frames sorted by time
    if len(picked) > max_frames:
        picked.sort(key=lambda x: -x[0])
        trimmed = []
        for item in picked:
            if all(float(np.abs(item[3] - p[3]).mean()) >= 7.0 for p in trimmed):
                trimmed.append(item)
            if len(trimmed) >= max_frames:
                break
        if len(trimmed) < max_frames:
            seen_t = {x[1] for x in trimmed}
            for item in picked:
                if item[1] not in seen_t:
                    trimmed.append(item)
                    seen_t.add(item[1])
                if len(trimmed) >= max_frames:
                    break
        picked = trimmed

    picked.sort(key=lambda x: x[1])
    saved: list[Path] = []
    for rank, (_, t_sec, sp, _) in enumerate(picked, 1):
        mm, ss = divmod(t_sec, 60)
        dst = out_dir / f"kf_{rank:02d}_{mm:02d}m{ss:02d}s.jpg"
        shutil.copy2(sp, dst)
        saved.append(dst)

    shutil.rmtree(sample_dir, ignore_errors=True)
    return saved


def package_video_item(s: requests.Session, item: dict[str, Any], job_id: str, work_dir: Path) -> tuple[dict[str, Any], list[Path]]:
    tmp_dir = Path(tempfile.mkdtemp(prefix=f"dy_{job_id}_"))
    assets: list[Path] = []
    try:
        vh264 = item.get("video_h264") or {}
        vhires = item.get("video_hires") or {}
        h264_urls = vh264.get("urls") or []
        hires_urls = vhires.get("urls") or []

        raw_mp4 = tmp_dir / "raw_h264.mp4"
        if not download_from_candidates(s, h264_urls, raw_mp4, min_bytes=65536, expect_mp4=True):
            raise RuntimeError(f"Failed downloading H264 video for {item['aweme_id']}")

        # If input stream happened to be H265 (no H264 stream existed), transcode to H264 cleanly;
        # otherwise `-c copy -movflags +faststart` keeps 100% original frames, fps, resolution, audio!
        is_hevc = bool(vh264.get("is_h265"))
        out_mp4 = work_dir / f"{job_id}.mp4"
        if not is_hevc:
            subprocess.run(
                [
                    "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                    "-i", str(raw_mp4),
                    "-c", "copy", "-movflags", "+faststart",
                    str(out_mp4),
                ],
                check=True,
            )
        else:
            subprocess.run(
                [
                    "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                    "-i", str(raw_mp4),
                    "-c:v", "libx264", "-preset", "fast", "-crf", "19", "-pix_fmt", "yuv420p",
                    "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart",
                    str(out_mp4),
                ],
                check=True,
            )

        mp4_parts = [out_mp4]
        if out_mp4.stat().st_size > 84 * 1024 * 1024:
            seg_pattern = str(work_dir / f"{job_id}_part%02d.mp4")
            subprocess.run(
                [
                    "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                    "-i", str(out_mp4),
                    "-c", "copy", "-f", "segment", "-segment_time", "600", "-reset_timestamps", "1",
                    seg_pattern,
                ],
                check=True,
            )
            out_mp4.unlink(missing_ok=True)
            mp4_parts = sorted(work_dir.glob(f"{job_id}_part*.mp4"))
        assets.extend(mp4_parts)

        # Prefer higher-res stream (e.g. 1920x1440) for razor-sharp text keyframes!
        kf_source = raw_mp4
        hires_w = int(vhires.get("width") or 0)
        h264_w = int(vh264.get("width") or 0)
        if hires_urls and hires_w > h264_w:
            cand_hires = tmp_dir / "raw_hires.mp4"
            if download_from_candidates(s, hires_urls, cand_hires, min_bytes=65536, expect_mp4=True):
                kf_source = cand_hires

        kf_dir = tmp_dir / "keyframes"
        kf_dir.mkdir(parents=True, exist_ok=True)
        keyframes = extract_scene_keyframes(kf_source, kf_dir, max_frames=36)
        kf_tar = work_dir / f"{job_id}_keyframes.tar.gz"
        with tarfile.open(kf_tar, "w:gz") as tf:
            for kf in keyframes:
                tf.add(kf, arcname=kf.name)
        assets.append(kf_tar)

        seq = int(item.get("seq") or 0)
        title = clean_episode_title(item.get("desc", ""), seq, "video")
        pub_ts = int(item.get("create_time") or 0)
        pub_iso = (
            dt.datetime.fromtimestamp(pub_ts, dt.timezone(dt.timedelta(hours=8))).strftime("%Y-%m-%d %H:%M")
            if pub_ts else ""
        )
        res_label = f"{vh264.get('width', '?')}x{vh264.get('height', '?')}_H264_OrigFPS"
        if kf_source != raw_mp4:
            res_label += f"+{vhires.get('width', '?')}x{vhires.get('height', '?')}_KF"

        meta = {
            "job_id": job_id,
            "seq": seq,
            "aweme_id": item["aweme_id"],
            "kind": "video",
            "title": title,
            "desc": item.get("desc", ""),
            "owner": item.get("owner", "jadespart"),
            "pubdate": pub_ts,
            "pubdate_iso": pub_iso,
            "duration_sec": int(item.get("duration_sec") or 0),
            "url": item.get("url", f"https://www.douyin.com/video/{item['aweme_id']}"),
            "quality_label": res_label,
            "stats": item.get("stats", {}),
            "top_comments": item.get("top_comments", []),
            "mp4_files": [p.name for p in mp4_parts],
            "mp4_sizes_mb": [round(p.stat().st_size / (1024 * 1024), 2) for p in mp4_parts],
            "keyframes_archive": kf_tar.name,
            "keyframe_count": len(keyframes),
            "packed_at": now_iso(),
        }
        meta_path = work_dir / f"{job_id}_meta.json"
        meta_path.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
        assets.append(meta_path)
        return meta, assets
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def package_images_item(s: requests.Session, item: dict[str, Any], job_id: str, work_dir: Path) -> tuple[dict[str, Any], list[Path]]:
    tmp_dir = Path(tempfile.mkdtemp(prefix=f"dy_img_{job_id}_"))
    assets: list[Path] = []
    try:
        imgs_dir = tmp_dir / "images"
        imgs_dir.mkdir(parents=True, exist_ok=True)
        saved_imgs: list[Path] = []
        for idx, im in enumerate(item.get("images") or [], 1):
            dst = imgs_dir / f"slide_{idx:02d}.jpg"
            if download_from_candidates(s, im.get("urls") or [], dst, min_bytes=4096, expect_mp4=False):
                # Ensure valid JPEG/PNG readable by PIL; re-save WebP as JPEG if needed
                try:
                    with Image.open(dst) as pil_im:
                        if pil_im.format not in ("JPEG", "PNG"):
                            pil_im.convert("RGB").save(dst, format="JPEG", quality=95)
                except Exception:
                    pass
                saved_imgs.append(dst)

        if not saved_imgs:
            raise RuntimeError(f"No images downloaded for carousel {item['aweme_id']}")

        kf_tar = work_dir / f"{job_id}_keyframes.tar.gz"
        with tarfile.open(kf_tar, "w:gz") as tf:
            for im_p in saved_imgs:
                tf.add(im_p, arcname=im_p.name)
        assets.append(kf_tar)

        # Build mixed-aspect-ratio safe H.264 slideshow MP4 (+ BGM if present) so Gemini Carbon
        # can watch it as a video AND inspect raw slides from keyframes_url!
        norm_dir = tmp_dir / "norm"
        norm_dir.mkdir(parents=True, exist_ok=True)
        seg_files: list[Path] = []
        for idx, im_p in enumerate(saved_imgs, 1):
            seg = norm_dir / f"seg_{idx:02d}.mp4"
            subprocess.run(
                [
                    "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                    "-loop", "1", "-t", "5", "-i", str(im_p),
                    "-vf", "scale=1920:1920:force_original_aspect_ratio=decrease,pad=1920:1920:(ow-iw)/2:(oh-ih)/2:black,format=yuv420p",
                    "-r", "2", "-c:v", "libx264", "-preset", "fast", "-crf", "18",
                    str(seg),
                ],
                check=True,
            )
            seg_files.append(seg)

        concat_txt = norm_dir / "concat.txt"
        concat_txt.write_text("\n".join(f"file '{p.as_posix()}'" for p in seg_files), encoding="utf-8")
        silent_mp4 = norm_dir / "slideshow.mp4"
        subprocess.run(
            [
                "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                "-f", "concat", "-safe", "0", "-i", str(concat_txt),
                "-c", "copy", str(silent_mp4),
            ],
            check=True,
        )

        bgm_path = tmp_dir / "bgm.mp3"
        has_bgm = download_from_candidates(s, item.get("music_urls") or [], bgm_path, min_bytes=4096, expect_mp4=False)
        out_mp4 = work_dir / f"{job_id}.mp4"
        if has_bgm:
            subprocess.run(
                [
                    "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                    "-i", str(silent_mp4), "-i", str(bgm_path),
                    "-map", "0:v:0", "-map", "1:a:0",
                    "-c:v", "copy", "-c:a", "aac", "-b:a", "128k",
                    "-shortest", "-movflags", "+faststart",
                    str(out_mp4),
                ],
                check=True,
            )
        else:
            shutil.copy2(silent_mp4, out_mp4)
        assets.append(out_mp4)

        seq = int(item.get("seq") or 0)
        title = clean_episode_title(item.get("desc", ""), seq, "images", len(saved_imgs))
        pub_ts = int(item.get("create_time") or 0)
        pub_iso = (
            dt.datetime.fromtimestamp(pub_ts, dt.timezone(dt.timedelta(hours=8))).strftime("%Y-%m-%d %H:%M")
            if pub_ts else ""
        )

        meta = {
            "job_id": job_id,
            "seq": seq,
            "aweme_id": item["aweme_id"],
            "kind": "images",
            "title": title,
            "desc": item.get("desc", ""),
            "owner": item.get("owner", "jadespart"),
            "pubdate": pub_ts,
            "pubdate_iso": pub_iso,
            "duration_sec": len(saved_imgs) * 5,
            "url": item.get("url", f"https://www.douyin.com/note/{item['aweme_id']}"),
            "quality_label": f"Carousel_{len(saved_imgs)}P_OrigRes",
            "stats": item.get("stats", {}),
            "top_comments": item.get("top_comments", []),
            "mp4_files": [out_mp4.name],
            "mp4_sizes_mb": [round(out_mp4.stat().st_size / (1024 * 1024), 2)],
            "keyframes_archive": kf_tar.name,
            "keyframe_count": len(saved_imgs),
            "packed_at": now_iso(),
        }
        meta_path = work_dir / f"{job_id}_meta.json"
        meta_path.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
        assets.append(meta_path)
        return meta, assets
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def main():
    parser = argparse.ArgumentParser(description="DouyinNightWatch Cloud Packer")
    parser.add_argument("--manifest-file", default="", help="Path to Douyin manifest JSON")
    parser.add_argument("--aweme-ids", default="", help="Comma-separated aweme_ids for this shard")
    parser.add_argument("--focus", default="", help="Series/episode analysis focus")
    parser.add_argument("--batch-title", default="", help="Human label for this batch")
    parser.add_argument("--queue-file", default="data/queue.json")
    parser.add_argument("--out-dir", default="/tmp/dy_pack_assets")
    parser.add_argument("--repo", default="PuddingTower/douyin-nightwatch")
    parser.add_argument("--release-tag", default="media-inbox")
    parser.add_argument("--workers", type=int, default=2)
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--plan-shards-out", default="")
    parser.add_argument("--shards", type=int, default=8)
    parser.add_argument("--merge-metas-dir", default="")
    args = parser.parse_args()

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    queue_path = Path(args.queue_file)
    queue_path.parent.mkdir(parents=True, exist_ok=True)

    queue_data = (
        json.loads(queue_path.read_text(encoding="utf-8"))
        if queue_path.exists()
        else {"updatedAt": now_iso(), "batches": [], "items": []}
    )

    default_focus = (
        "按集号严格顺序深度拆解：1) 逐字转录所有聊天记录(QQ/网吧弹窗/贴吧/表格/寻人启事/记事本)与人物对话；"
        "2) 原文保留任何编码乱码或异常字符(如 银斤拷/锟斤拷 类线索)并给出解码推演；"
        "3) 记录精确到秒的画面闪帧、异常音效、日期时间节点与热评补充细节；"
        "4) 结合前序集数串联人物关系、状态变化(失踪/正在回来/已回来)与全案规则逻辑。"
    )

    if args.merge_metas_dir:
        metas_root = Path(args.merge_metas_dir)
        meta_files = sorted(metas_root.rglob("*_meta.json"))
        ts_tag = dt.datetime.now(dt.timezone(dt.timedelta(hours=8))).strftime("%Y%m%d_%H%M%S")
        batch_id = f"batch_{ts_tag}"
        base_dl = f"https://github.com/{args.repo}/releases/download/{args.release_tag}"
        existing_by_job = {it.get("job_id"): it for it in queue_data.get("items", [])}
        focus_val = args.focus.strip() or default_focus

        metas = [json.loads(mf.read_text(encoding="utf-8")) for mf in meta_files]
        metas.sort(key=lambda m: (int(m.get("seq") or 0), int(m.get("pubdate") or 0)))

        added = 0
        for idx, meta in enumerate(metas, 1):
            job_id = meta["job_id"]
            record = {
                "job_id": job_id,
                "batch_id": batch_id,
                "order": int(meta.get("seq") or idx),
                "status": "ready",
                "aweme_id": meta["aweme_id"],
                "kind": meta.get("kind", "video"),
                "title": meta["title"],
                "owner": meta.get("owner", "jadespart"),
                "duration_sec": meta.get("duration_sec", 0),
                "pubdate_iso": meta.get("pubdate_iso", ""),
                "url": meta["url"],
                "quality_label": meta.get("quality_label", ""),
                "mp4_urls": [f"{base_dl}/{fn}" for fn in meta.get("mp4_files", [])],
                "mp4_sizes_mb": meta.get("mp4_sizes_mb", []),
                "keyframes_url": f"{base_dl}/{meta['keyframes_archive']}",
                "meta_url": f"{base_dl}/{job_id}_meta.json",
                "focus": focus_val,
                "queued_at": now_iso(),
                "completed_at": None,
            }
            if job_id in existing_by_job:
                existing_by_job[job_id].update(record)
            else:
                queue_data["items"].append(record)
            added += 1

        queue_data["items"].sort(key=lambda x: (int(x.get("order") or 0), str(x.get("pubdate_iso") or "")))
        if added > 0:
            queue_data.setdefault("batches", []).insert(0, {
                "batch_id": batch_id,
                "title": args.batch_title.strip() or f"抖音精读批次 {ts_tag}（共 {added} 期）",
                "focus": focus_val,
                "total_items": added,
                "created_at": now_iso(),
            })
            queue_data["updatedAt"] = now_iso()
            queue_data["ready_count"] = sum(1 for it in queue_data["items"] if it.get("status") == "ready")
            queue_data["done_count"] = sum(1 for it in queue_data["items"] if it.get("status") == "done")
            queue_path.write_text(json.dumps(queue_data, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"[merge] Merged {added} Douyin bundle(s) into {queue_path}.")
        return

    if not args.manifest_file:
        raise SystemExit("--manifest-file is required unless --merge-metas-dir is set.")

    manifest = json.loads(Path(args.manifest_file).read_text(encoding="utf-8"))
    all_items: list[dict[str, Any]] = manifest.get("items") or []
    existing_ready = {it.get("aweme_id") for it in queue_data.get("items", []) if it.get("status") == "ready"}

    if args.plan_shards_out:
        filtered = [
            it for it in all_items
            if args.force or it.get("aweme_id") not in existing_ready
        ]
        n_shards = min(max(1, args.shards), max(1, len(filtered)))
        shards_out = []
        if filtered:
            for s_idx in range(n_shards):
                chunk = filtered[s_idx::n_shards]
                if chunk:
                    shards_out.append({
                        "shard": s_idx,
                        "aweme_ids": ",".join(str(c["aweme_id"]) for c in chunk),
                    })
        Path(args.plan_shards_out).write_text(
            json.dumps({"total": len(filtered), "shards": shards_out}, ensure_ascii=False),
            encoding="utf-8",
        )
        print(f"[plan] Planned {len(filtered)} Douyin post(s) across {len(shards_out)} shard(s).")
        return

    wanted = {x.strip() for x in args.aweme_ids.split(",") if x.strip()} if args.aweme_ids else None
    to_pack = [it for it in all_items if (wanted is None or str(it.get("aweme_id")) in wanted)]

    def _worker(it: dict[str, Any]) -> tuple[str, dict[str, Any] | None]:
        aid = str(it["aweme_id"])
        seq = int(it.get("seq") or 0)
        job_id = f"dy_ep{seq:02d}_{aid}"
        s = requests.Session()
        print(f"[pack] #{seq:02d} {aid} ({it.get('kind')}) -> {job_id} ...")
        try:
            if it.get("kind") == "images":
                meta, _ = package_images_item(s, it, job_id, out_dir)
            else:
                meta, _ = package_video_item(s, it, job_id, out_dir)
            return job_id, meta
        except Exception as exc:
            print(f"[error] Failed packing #{seq:02d} {aid}: {exc}")
            return job_id, None

    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, min(args.workers, 4))) as pool:
        results = list(pool.map(_worker, to_pack))

    ok = sum(1 for _, m in results if m is not None)
    print(f"[shard done] Packed {ok}/{len(to_pack)} item(s) into {out_dir}.")


if __name__ == "__main__":
    main()
