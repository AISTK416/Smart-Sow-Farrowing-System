#!/usr/bin/env python3
"""MinIO 落盘：把抽帧图和同一帧的识别结果成对写进对象存储，命名严格对齐帧号。

对象布局（帧号是主键，图和结果只差扩展名，都在同一个"目录"下）：
    {bucket}/{prefix}/{YYYY-MM-DD}/000042.jpg    抽帧原图
    {bucket}/{prefix}/{YYYY-MM-DD}/000042.json   同一帧的识别结果

例：
    pigcam/cam_ch1/2026-11-13/000042.jpg
    pigcam/cam_ch1/2026-11-13/000042.json

其中 000042 与本地 analysis.log 的「第42帧」完全对应，日期取该帧 jpg 的 mtime，
所以断点续跑、重启进程后重新上传，算出来的 key 依然是同一个，不会产生重复对象。

设计取舍：
  * 上传失败不阻塞分析主流程，只降级并进入 60 秒熔断，避免网络抖动时每帧卡 5 秒
  * 失败帧写进 out_dir/retry/，下次启动优先补传，网络恢复后不会丢图
  * 同名对象已存在就跳过，重启补跑历史帧不会重复消耗带宽
"""
from __future__ import annotations

import json
import os
import time
from io import BytesIO
from typing import Optional

DEFAULT_BUCKET = os.environ.get("MINIO_BUCKET", "pigcam")


def normalize_endpoint(endpoint: str):
    """接受 http://host:9000 / https://host / host:9000，返回 (host:port, secure)。"""
    ep = (endpoint or "").strip()
    if not ep:
        return "", False
    for scheme, secure in (("https://", True), ("http://", False)):
        if ep.startswith(scheme):
            return ep[len(scheme):].strip("/"), secure
    return ep.strip("/"), False


class MinioSink:
    def __init__(self, endpoint: str = "", access_key: str = "", secret_key: str = "",
                 bucket: str = DEFAULT_BUCKET, prefix: str = "", secure: Optional[bool] = None,
                 public_read: bool = True, cooldown: float = 60.0):
        host, ep_secure = normalize_endpoint(endpoint)
        self.host = host
        self.secure = ep_secure if secure is None else bool(secure)
        self.access_key = access_key
        self.secret_key = secret_key
        self.bucket = bucket or DEFAULT_BUCKET
        self.prefix = (prefix or "").strip("/")
        self.public_read = public_read
        self.cooldown = cooldown
        # 三个要素齐了才启用；缺任何一个就整体降级成"只落本地"
        self.enabled = bool(host and access_key and self.secret_key)
        self._client = None
        self._bucket_ready = False
        self._broken_until = 0.0
        self.uploaded = 0
        self.skipped = 0
        self.failed = 0
        self.last_key = ""

    # ------------------------------------------------------------------ 连接
    @property
    def client(self):
        if self._client is None:
            from minio import Minio  # 延迟导入：没装 SDK 也能跑本地模式
            self._client = Minio(self.host, access_key=self.access_key,
                                 secret_key=self.secret_key, secure=self.secure)
        return self._client

    def ensure_bucket(self) -> None:
        """首次上传前建桶；建完顺手开匿名只读，方便大屏/前端直接贴图片 URL。"""
        if self._bucket_ready:
            return
        c = self.client
        if not c.bucket_exists(self.bucket):
            c.make_bucket(self.bucket)
            print(f"[minio] 已创建 bucket {self.bucket}", flush=True)
            if self.public_read:
                self._set_public_read()
        self._bucket_ready = True

    def _set_public_read(self) -> None:
        policy = {
            "Version": "2012-10-17",
            "Statement": [{
                "Effect": "Allow",
                "Principal": {"AWS": ["*"]},
                "Action": ["s3:GetObject"],
                "Resource": [f"arn:aws:s3:::{self.bucket}/*"],
            }],
        }
        try:
            self.client.set_bucket_policy(self.bucket, json.dumps(policy))
            print(f"[minio] bucket {self.bucket} 已开匿名只读", flush=True)
        except Exception as e:  # noqa: BLE001
            print(f"[minio] 设置匿名只读失败（不影响上传）: {type(e).__name__}: {e}", flush=True)

    # ------------------------------------------------------------------ 命名
    def key_for(self, seq: int, ext: str, mtime: Optional[float] = None) -> str:
        """{prefix}/{YYYY-MM-DD}/{seq:06d}.{ext}，日期按帧的落盘时间算。"""
        day = time.strftime("%Y-%m-%d", time.localtime(mtime or time.time()))
        parts = [p for p in (self.prefix, day, f"{seq:06d}.{ext}") if p]
        return "/".join(parts)

    def url_for(self, key: str) -> str:
        if not key or not self.public_read:
            return ""
        scheme = "https" if self.secure else "http"
        return f"{scheme}://{self.host}/{self.bucket}/{key}"

    def _exists(self, key: str) -> bool:
        try:
            self.client.stat_object(self.bucket, key)
            return True
        except Exception:  # noqa: BLE001
            return False

    # ------------------------------------------------------------------ 写入
    def upload_frame(self, seq: int, img_path, result: dict) -> Optional[dict]:
        """上传一帧的图片 + 同帧结果。返回 {bucket, image, result, url} 或 None（失败/禁用）。"""
        if not self.enabled:
            return None
        if time.monotonic() < self._broken_until:
            self.skipped += 1
            return None

        try:
            mtime = os.path.getmtime(img_path)
        except OSError:
            mtime = time.time()
        img_key = self.key_for(seq, "jpg", mtime)
        meta_key = self.key_for(seq, "json", mtime)

        try:
            self.ensure_bucket()
            c = self.client
            if self._exists(img_key):
                self.skipped += 1
            else:
                c.fput_object(self.bucket, img_key, str(img_path),
                              content_type="image/jpeg")
                self.uploaded += 1

            meta = dict(result or {})
            # 结果对象里自带互指关系：拿 json 就能找到图，拿图也能找到结果
            meta["minio"] = {"bucket": self.bucket, "image": img_key,
                             "result": meta_key, "url": self.url_for(img_key)}
            body = json.dumps(meta, ensure_ascii=False, indent=1).encode("utf-8")
            c.put_object(self.bucket, meta_key, BytesIO(body), len(body),
                         content_type="application/json; charset=utf-8")

            self.last_key = img_key
            self._broken_until = 0.0
            return {"bucket": self.bucket, "image": img_key, "result": meta_key,
                    "url": self.url_for(img_key)}
        except Exception as e:  # noqa: BLE001
            self.failed += 1
            self._broken_until = time.monotonic() + self.cooldown
            print(f"[minio] 上传失败，{self.cooldown:.0f}s 内暂停重试: "
                  f"{type(e).__name__}: {e}", flush=True)
            return None

    # ------------------------------------------------------------------ 观测
    def summary(self) -> dict:
        return {
            "enabled": self.enabled,
            "endpoint": self.host,
            "bucket": self.bucket,
            "prefix": self.prefix,
            "uploaded": self.uploaded,
            "skipped": self.skipped,
            "failed": self.failed,
            "last_key": self.last_key,
            "cooldown_left_s": round(max(0.0, self._broken_until - time.monotonic()), 1),
        }


def guess_prefix(source: str) -> str:
    """从拉流地址推断前缀：rtsp://ip:8554/cam_ch1 -> cam_ch1；本地文件 -> live。"""
    s = (source or "").rstrip("/")
    if s.startswith("rtsp://") or s.startswith("rtmp://") or s.startswith("http"):
        tail = s.rsplit("/", 1)[-1]
        if tail and "." not in tail:
            return tail
        return "live"
    return "live"
