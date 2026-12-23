#!/usr/bin/env python3
"""把本地已经分析完的抽帧批量回填进 MinIO。

用途：
  1. 验证对象命名（cam_ch1/2026-11-13/000042.jpg + 000042.json）
  2. 把接入 MinIO 之前跑出来的历史结果一次性导入，不用重跑推理

结果来源是 analysis.log 里的「第42帧 阶段:产出中 仔猪:3头」，所以回填出来的
对象名与当初打印的帧号严格一致。

    ./venv/bin/python qwen3vl_stream/backfill_minio.py --out-dir outputs/live
    ./venv/bin/python qwen3vl_stream/backfill_minio.py --out-dir outputs/live --limit 3 --dry-run
"""
from __future__ import annotations

import argparse
import os
import re
import sys
import time
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from minio_sink import DEFAULT_BUCKET, MinioSink, guess_prefix  # noqa: E402

LINE_RE = re.compile(r"第\s*(\d+)\s*帧\s+(.*)$")
DETAIL_RE = re.compile(r"阶段[:：]\s*(\S+)\s+仔猪[:：]\s*(\d+)")


def parse_log(path: Path) -> dict:
    out = {}
    if not path.exists():
        return out
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        m = LINE_RE.search(line)
        if not m:
            continue
        seq, rest = int(m.group(1)), m.group(2)
        d = DETAIL_RE.search(rest)
        out[seq] = {
            "stage": d.group(1) if d else "未知",
            "piglet_count": int(d.group(2)) if d else 0,
            "dystocia": "难产" in rest,
            "crushed_piglet": "压仔" in rest,
            "text": rest.split(" | minio=")[0].strip(),
        }
    return out


def main() -> int:
    p = argparse.ArgumentParser(description="把本地抽帧回填到 MinIO")
    p.add_argument("--out-dir", default=os.environ.get("LIVE_OUT_DIR", "outputs/live"))
    p.add_argument("--minio-endpoint", default=os.environ.get("MINIO_ENDPOINT", ""))
    p.add_argument("--minio-access-key", default=os.environ.get("MINIO_ACCESS_KEY", ""))
    p.add_argument("--minio-secret-key", default=os.environ.get("MINIO_SECRET_KEY", ""))
    p.add_argument("--minio-bucket", default=os.environ.get("MINIO_BUCKET", DEFAULT_BUCKET))
    p.add_argument("--minio-prefix", default=os.environ.get("MINIO_PREFIX", ""))
    p.add_argument("--source", default=os.environ.get("RTSP_SOURCE", "rtsp://192.168.4.142:8554/cam_ch1"))
    p.add_argument("--limit", type=int, default=0, help="只传前 N 帧，0=全部")
    p.add_argument("--dry-run", action="store_true", help="只打印将要使用的对象名，不真上传")
    args = p.parse_args()

    out_dir = Path(args.out_dir)
    images = sorted(out_dir.glob("images/*.jpg"))
    if not images:
        print(f"[backfill] {out_dir}/images 下没有图片")
        return 1

    logs = parse_log(out_dir / "analysis.log")
    sink = MinioSink(endpoint=args.minio_endpoint, access_key=args.minio_access_key,
                     secret_key=args.minio_secret_key, bucket=args.minio_bucket,
                     prefix=args.minio_prefix or guess_prefix(args.source))
    print(f"[backfill] 待处理 {len(images)} 张，日志里解析到 {len(logs)} 条结果")
    print(f"[backfill] 目标 {sink.host or '(未配置)'} bucket={sink.bucket} prefix={sink.prefix}")

    todo = images[:args.limit] if args.limit > 0 else images
    ok = skip = miss = 0
    t0 = time.time()
    for img in todo:
        try:
            seq = int(img.stem)
        except ValueError:
            continue
        r = logs.get(seq)
        if r is None:
            miss += 1
            print(f"[backfill] {img.name} 在日志里找不到识别结果，跳过")
            continue
        result = {
            "seq": seq,
            "frame": f"{seq:06d}",
            "stage": r["stage"],
            "piglet_count": r["piglet_count"],
            "dystocia": r["dystocia"],
            "crushed_piglet": r["crushed_piglet"],
            "text": r["text"],
            "source": args.source,
            "model": "backfill",
            "analyzed_at": time.strftime("%Y-%m-%d %H:%M:%S",
                                         time.localtime(os.path.getmtime(img))),
            "backfilled": True,
        }
        if args.dry_run:
            print(f"  {sink.key_for(seq, 'jpg', os.path.getmtime(img))}  <- {r['text']}")
            continue
        obj = sink.upload_frame(seq, img, result)
        if obj is None:
            print(f"[backfill] 第{seq}帧 上传失败，中止")
            break
        ok += 1
        print(f"  ✓ {obj['image']}   {r['text']}")

    if args.dry_run:
        print(f"[backfill] dry-run 结束，共 {len(todo)} 张")
        return 0

    dt = time.time() - t0
    print(f"[backfill] 完成：上传 {ok}，跳过(已存在) {sink.skipped}，无结果 {miss}，"
          f"失败 {sink.failed}，耗时 {dt:.1f}s")
    return 0 if sink.failed == 0 else 2


if __name__ == "__main__":
    raise SystemExit(main())
