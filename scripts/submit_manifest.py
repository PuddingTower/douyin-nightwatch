#!/usr/bin/env python3
"""
Local Submitter: Compress Douyin manifest JSON (zero cookies/secrets) -> upload tiny
manifest asset (~50 KB) -> trigger GitHub Actions parallel pack.yml.
"""

from __future__ import annotations

import argparse
import datetime as dt
import gzip
import json
import re
import subprocess
import tempfile
from pathlib import Path

SECRET_RE = re.compile(
    r"(sessionid|odin_tt|passport_csrf_token|ghp_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|gho_[A-Za-z0-9]{20,}|AIza[0-9A-Za-z\-_]{30,})",
    re.I,
)


def main():
    parser = argparse.ArgumentParser(description="Submit Douyin manifest to GitHub Actions packer")
    parser.add_argument("--manifest", required=True, help="Path to local manifest JSON")
    parser.add_argument("--repo", default="PuddingTower/douyin-nightwatch")
    parser.add_argument("--batch-title", default="")
    parser.add_argument("--focus", default="")
    parser.add_argument("--force", action="store_true")
    args = parser.parse_args()

    src = Path(args.manifest)
    raw_obj = json.loads(src.read_text(encoding="utf-8"))

    # Keep only public CDN links & metadata/comments
    slim_items = []
    for it in raw_obj.get("items", []):
        copy_it = dict(it)
        if copy_it.get("video_h264"):
            vh = dict(copy_it["video_h264"])
            cdn = [u for u in (vh.get("urls") or []) if "douyinvod.com" in u]
            vh["urls"] = (cdn[:2] or (vh.get("urls") or [])[:2])
            copy_it["video_h264"] = vh
        if copy_it.get("video_hires"):
            vr = dict(copy_it["video_hires"])
            cdn = [u for u in (vr.get("urls") or []) if "douyinvod.com" in u]
            vr["urls"] = (cdn[:2] or (vr.get("urls") or [])[:2])
            copy_it["video_hires"] = vr
        if copy_it.get("images"):
            copy_it["images"] = [
                {**im, "urls": (im.get("urls") or [])[:2]}
                for im in copy_it["images"]
            ]
        slim_items.append(copy_it)

    slim_obj = {
        "creator": raw_obj.get("creator", ""),
        "series": raw_obj.get("series", ""),
        "extracted_at": raw_obj.get("extracted_at", ""),
        "count": len(slim_items),
        "items": slim_items,
    }
    raw_bytes = json.dumps(slim_obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if SECRET_RE.search(raw_bytes.decode("utf-8", errors="ignore")):
        raise SystemExit("[security] Refusing to upload: secret-like field detected in manifest!")

    ts = dt.datetime.now().strftime("%Y%m%d_%H%M%S")
    asset_name = f"manifest_{ts}.json.gz"

    with tempfile.TemporaryDirectory() as td:
        gz_path = Path(td) / asset_name
        gz_path.write_bytes(gzip.compress(raw_bytes))
        print(f"[submit] Compressed {len(raw_bytes)}B -> {gz_path.stat().st_size}B ({asset_name})")

        # Ensure media-inbox release exists
        chk = subprocess.run(
            ["gh", "release", "view", "media-inbox", "-R", args.repo],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
        )
        if chk.returncode != 0:
            subprocess.run(
                [
                    "gh", "release", "create", "media-inbox", "-R", args.repo,
                    "--title", "DouyinNightWatch Media Inbox",
                    "--notes", "Multimodal video and image bundles for Gemini Task consumption.",
                ],
                check=True,
            )

        subprocess.run(
            ["gh", "release", "upload", "media-inbox", str(gz_path), "-R", args.repo, "--clobber"],
            check=True,
        )

    cmd = [
        "gh", "workflow", "run", "pack.yml", "-R", args.repo,
        "-f", f"manifest_asset={asset_name}",
        "-f", f"force={'true' if args.force else 'false'}",
    ]
    if args.batch_title:
        cmd += ["-f", f"batch_title={args.batch_title}"]
    if args.focus:
        cmd += ["-f", f"focus={args.focus}"]

    subprocess.run(cmd, check=True)
    print(f"[submit] Dispatched pack.yml with {asset_name} -> {args.repo}")


if __name__ == "__main__":
    main()
