#!/usr/bin/env python3
"""RTSP / 本地视频 → 抽帧落盘 → Qwen3-VL 分析（在线监控增强版）

相对原版（DGX 上那版）的改动：
  1. --api-base                OpenAI 兼容服务地址（默认 127.0.0.1:8000，可用 VL_API_BASE 覆盖）
  2. --prompt full|compact     紧凑提示词，单帧 7.8s → 4.2s（实测见 prompts.py）
  3. RTSP 断流看门狗            连接/读取超时 + 长时间无帧强制重连
  4. --max-backlog             推理跟不上时丢弃最旧帧，保证结果是"现在"的
  5. --keep-images             图片转圈删除，避免把 6.9G 磁盘写满
  6. status.json + latest.jpg  外部可监控运行状态
  7. 告警合并                  同类型告警 N 秒内只推一次，避免每帧刷飞书
  8. MinIO 落盘                抽帧图与同帧识别结果成对写入，对象名严格对齐帧号
  9. 热成像副路                双光机 channel=2 单独拉一路，本地算热区/热团（不占 VLM），
                              夜间可见光看不清时用热源判断「有没有活体」，热团骤减判「疑似压仔」

MinIO 对象布局（000042 与 analysis.log 的「第42帧」一一对应）：
  pigcam/cam_ch1/2026-11-13/000042.jpg     抽帧原图
  pigcam/cam_ch1/2026-11-13/000042.json    同帧识别结果

用法：
  ./venv/bin/python qwen3vl_stream/stream_analyze.py \
      --source rtsp://192.168.4.142:8554/cam_ch1 \
      --out-dir outputs/live --every-sec 5 \
      --minio-endpoint 127.0.0.1:9000 \
      --minio-access-key pigadmin --minio-secret-key '***' \
      --feishu-webhook "" --push-url ""
"""
from __future__ import annotations

import argparse
import base64
import errno
import json
import os
import queue
import re
import shutil
import signal
import threading
import time
import urllib.error
import urllib.request
from io import BytesIO
from pathlib import Path
from typing import Optional

# 必须在 import cv2 之前设置：FFmpeg 后端在创建 VideoCapture 时读取
os.environ.setdefault(
    "OPENCV_FFMPEG_CAPTURE_OPTIONS",
    "rtsp_transport;tcp|fflags;nobuffer|flags;low_delay|max_delay;500000",
)

from PIL import Image, ImageStat  # noqa: E402
import numpy as np  # noqa: E402

from minio_sink import DEFAULT_BUCKET, MinioSink, guess_prefix  # noqa: E402
from prompts import PROMPTS  # noqa: E402

DEFAULT_SOURCE = os.environ.get("RTSP_SOURCE", "rtsp://192.168.4.142:8554/cam_ch1")
DEFAULT_API_BASE = os.environ.get("VL_API_BASE", "http://127.0.0.1:8000/v1")
DEFAULT_MODEL = os.environ.get("VL_MODEL", "qwen3vl-2b")
DEFAULT_OUT_DIR = os.environ.get("LIVE_OUT_DIR", "outputs/live")
DEFAULT_EVERY_SEC = 5.0
DEFAULT_MAX_NEW_TOKENS = 96
DEFAULT_JPEG_QUALITY = 85
DEFAULT_MAX_WIDTH = 640
DEFAULT_MIN_FREE_MB = 512
DEFAULT_MAX_BACKLOG = 0          # 0 = 只保留最新一帧；<0 = 不丢帧
DEFAULT_KEEP_IMAGES = 1000
DEFAULT_STALL_SEC = 20.0
DEFAULT_ALERT_INTERVAL = 60.0
DEFAULT_NIGHT_LUMA = 55.0        # 可见光平均亮度低于这个值就算「夜间」，热成像接管活体判定
DEFAULT_IR_MIN_AREA_PCT = 0.05   # 热团最小面积占比（%），低于它当 OSD 文字/噪点丢掉
DEFAULT_IR_FAIL_LIMIT = 6        # 热成像连续失败多少次后降级为单光（仍会每 60s 重试）
DEFAULT_FEISHU_WEBHOOK = (
    "https://open.feishu.cn/open-apis/bot/v2/hook/"
    "8fd5d564-cddb-451b-b8cc-c7b6bb66ceaf,cbf383a2-6afb-434d-960b-58ed6abfa1b0,195ade9d-19b7-4a0d-b35d-53dc17d12373"
)
DEFAULT_PUSH_URL = os.environ.get("PUSH_URL", "")

cv2 = None


class DiskFullError(OSError):
    pass


# --------------------------------------------------------------------- 推送
_last_push_err = {"t": 0.0}


def push_feishu(webhook: str, text: str) -> None:
    """webhook 可写多个机器人，用英文逗号分隔，一条告警同时推到所有群。"""
    if not webhook:
        return
    for url in [u.strip() for u in webhook.split(",") if u.strip()]:
        body = json.dumps({"msg_type": "text", "content": {"text": text}}, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json; charset=utf-8"},
                                     method="POST")
        try:
            with urllib.request.urlopen(req, timeout=8) as resp:
                resp.read()
            print(f"[feishu] pushed -> {url}", flush=True)
        except Exception as e:  # noqa: BLE001
            print(f"[feishu] push failed -> {url}: {e}", flush=True)


def push_http(url: str, payload: dict) -> None:
    """大屏推送。失败时每 60 秒只打印一次，避免刷屏。"""
    if not url:
        return
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json; charset=utf-8"},
                                 method="POST")
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            resp.read()
    except Exception as e:  # noqa: BLE001
        now = time.time()
        if now - _last_push_err["t"] > 60:
            _last_push_err["t"] = now
            print(f"[push] push failed ({url}): {e}（后续 60s 内不再提示）", flush=True)


# --------------------------------------------------------------------- 采集
def _ensure_cv2():
    global cv2
    if cv2 is None:
        import cv2 as _cv2
        cv2 = _cv2
    return cv2


def open_capture(source: str, open_timeout: float = 5.0, read_timeout: float = 8.0):
    """打开视频源。RTSP 用 FFMPEG 后端并开启连接/读取超时，断网时 read 不会永久卡死。"""
    cv2 = _ensure_cv2()
    src = str(source)
    if src.isdigit():
        cap = cv2.VideoCapture(int(src))
    elif src.startswith("rtsp://"):
        cap = cv2.VideoCapture()
        props = []
        if hasattr(cv2, "CAP_PROP_OPEN_TIMEOUT_MSEC"):
            props += [int(cv2.CAP_PROP_OPEN_TIMEOUT_MSEC), int(open_timeout * 1000)]
        if hasattr(cv2, "CAP_PROP_READ_TIMEOUT_MSEC"):
            props += [int(cv2.CAP_PROP_READ_TIMEOUT_MSEC), int(read_timeout * 1000)]
        ok = False
        try:
            ok = cap.open(src, cv2.CAP_FFMPEG, props) if props else cap.open(src, cv2.CAP_FFMPEG)
        except Exception:  # noqa: BLE001
            ok = False
        if not ok:
            cap.release()
            cap = cv2.VideoCapture(src, cv2.CAP_FFMPEG)
        cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
    else:
        cap = cv2.VideoCapture(src)
    if not cap.isOpened():
        try:
            cap.release()
        except Exception:  # noqa: BLE001
            pass
        raise RuntimeError(f"cannot open source: {src}")
    return cap


def is_disk_full(exc: BaseException) -> bool:
    if isinstance(exc, DiskFullError):
        return True
    if isinstance(exc, OSError):
        if exc.errno in {errno.ENOSPC, errno.EDQUOT}:
            return True
        if "no space" in str(exc).lower() or "enospc" in str(exc).lower():
            return True
    return False


def disk_free_mb(path: Path) -> float:
    return shutil.disk_usage(str(path)).free / (1024.0 * 1024.0)


def cache_path(cache_dir: Path, seq: int) -> Path:
    return cache_dir / f"{seq:06d}.jpg"


def save_compressed_jpg(frame, dest: Path, max_width: int, quality: int) -> None:
    cv2 = _ensure_cv2()
    h, w = frame.shape[:2]
    small = frame
    if w > max_width > 0:
        nh = max(1, int(round(h * max_width / float(w))))
        small = cv2.resize(frame, (max_width, nh), interpolation=cv2.INTER_AREA)
    tmp = dest.with_name(f".{dest.stem}.writing.jpg")
    try:
        ok = cv2.imwrite(str(tmp), small, [int(cv2.IMWRITE_JPEG_QUALITY), int(quality)])
    except OSError as e:
        if tmp.exists():
            tmp.unlink(missing_ok=True)
        if is_disk_full(e):
            raise DiskFullError("disk full") from e
        raise
    finally:
        if small is not frame:
            del small
    if not ok:
        if tmp.exists():
            tmp.unlink(missing_ok=True)
        raise DiskFullError(f"failed to write {tmp}")
    try:
        tmp.replace(dest)
    except OSError as e:
        if tmp.exists():
            tmp.unlink(missing_ok=True)
        if is_disk_full(e):
            raise DiskFullError("disk full") from e
        raise


class StreamGrabber(threading.Thread):
    def __init__(self, source: str, cache_dir: Path, seq_q: "queue.Queue[int]", seq_start: int,
                 stop: threading.Event, every_sec: float, max_width: int, jpeg_quality: int,
                 min_free_mb: float, max_backlog: int = 0, stall_sec: float = DEFAULT_STALL_SEC):
        super().__init__(daemon=True)
        self.source, self.cache_dir, self.seq_q, self.seq, self.stop = source, cache_dir, seq_q, seq_start, stop
        self.seq_lock = threading.Lock()
        self.every_sec = max(0.0, every_sec)
        self.max_width, self.jpeg_quality, self.min_free_mb = max_width, jpeg_quality, min_free_mb
        self.is_rtsp = str(source).startswith("rtsp://")
        self.is_http = str(source).startswith(("http://", "https://"))
        self.is_file = (not self.is_rtsp) and (not self.is_http) and (not str(source).isdigit())
        self.max_backlog = -1 if self.is_file else max_backlog
        self.stall_sec = stall_sec
        self.last_read = time.monotonic()
        self.reconnects = 0
        self.online = False
        self.frames_read = 0
        self.frames_saved = 0
        self.frames_dropped = 0

    def _next_seq(self) -> int:
        with self.seq_lock:
            self.seq += 1
            return self.seq

    def _watchdog(self, cap, session_end: threading.Event) -> None:
        """cap.read() 在部分平台上会忽略读超时；这里兜底：长时间没有新帧就强制释放。"""
        while not session_end.wait(1.0):
            if self.stop.is_set():
                return
            idle = time.monotonic() - self.last_read
            if idle > self.stall_sec:
                print(f"[rtsp] {idle:.0f}s 没有收到新帧，判定断流，强制释放并重连", flush=True)
                try:
                    cap.release()
                except Exception:  # noqa: BLE001
                    pass
                return

    def _drop_backlog(self) -> None:
        """队列积压时丢掉最旧的一帧，保证分析的是最新画面。"""
        if self.max_backlog < 0:
            return
        while self.seq_q.qsize() > self.max_backlog:
            try:
                old = self.seq_q.get_nowait()
            except queue.Empty:
                return
            cache_path(self.cache_dir, old).unlink(missing_ok=True)
            self.frames_dropped += 1
            print(f"[skip] 推理积压，丢弃第{old}帧（累计丢弃 {self.frames_dropped}）", flush=True)

    def run(self) -> None:
        if self.is_http:
            self._run_http()
            return
        cv2 = _ensure_cv2()
        backoff = 1.0
        while not self.stop.is_set():
            cap = None
            session_end = threading.Event()
            try:
                cap = open_capture(self.source)
                self.online = True
                self.last_read = time.monotonic()
                if self.reconnects:
                    print(f"[rtsp] 已重新连上（累计重连 {self.reconnects} 次）", flush=True)
                else:
                    print(f"[rtsp] 已连上 {self.source}", flush=True)
                backoff = 1.0
                threading.Thread(target=self._watchdog, args=(cap, session_end), daemon=True).start()
                last_keep_t: Optional[float] = None
                while not self.stop.is_set():
                    # grab() 只取包不解码，比逐帧 read() 省很多 CPU；到点才 retrieve() 出图像
                    if not cap.grab():
                        if self.is_file:
                            cap.set(cv2.CAP_PROP_POS_FRAMES, 0)
                            continue
                        print("[rtsp] 读帧失败，准备重连", flush=True)
                        break
                    self.last_read = time.monotonic()
                    self.frames_read += 1
                    now = time.monotonic()
                    if self.every_sec > 0:
                        keep = last_keep_t is None or (now - last_keep_t) >= self.every_sec
                    else:
                        keep = True
                    if not keep:
                        continue
                    ok, frame = cap.retrieve()
                    if not ok or frame is None:
                        del frame
                        continue
                    last_keep_t = now
                    if disk_free_mb(self.cache_dir) < self.min_free_mb:
                        print("[disk] 剩余空间不足，停止采集", flush=True)
                        self.stop.set()
                        del frame
                        break
                    n = self._next_seq()
                    try:
                        save_compressed_jpg(frame, cache_path(self.cache_dir, n),
                                            self.max_width, self.jpeg_quality)
                    except Exception as e:  # noqa: BLE001
                        del frame
                        if is_disk_full(e):
                            self.stop.set()
                            break
                        continue
                    del frame
                    self.frames_saved += 1
                    self._drop_backlog()
                    self.seq_q.put(n)
            except Exception as e:  # noqa: BLE001
                if is_disk_full(e):
                    self.stop.set()
                elif not self.stop.is_set():
                    print(f"[rtsp] 连接异常: {type(e).__name__}: {e}", flush=True)
            finally:
                self.online = False
                session_end.set()
                if cap is not None:
                    cap.release()
            if self.stop.is_set():
                break
            self.reconnects += 1
            print(f"[rtsp] {backoff:.0f}s 后重连（第 {self.reconnects} 次）", flush=True)
            self.stop.wait(backoff)
            # 每次失败都会新开一个 TCP/RTSP 会话，退避太短会把摄像机/隧道的会话表刷爆，
            # 等链路恢复反而连不上（现场踩过：老会话还在出流，新连接一个都进不来）。
            # 前 10 次 30 秒封顶，之后放到 2 分钟，宁可慢也不压垮对端。
            cap = 120.0 if self.reconnects >= 10 else 30.0
            backoff = min(backoff * 2, cap)

    def _run_http(self) -> None:
        """订阅后台已经拉好的 MJPEG（页面和 AI 共用一路摄像头会话）。

        为什么不让流水线自己开 RTSP：这台双光机的同一路码流只给一个会话，
        页面一开、流水线再开，两边就会互相把对方挤掉（实测页面黑屏、ffmpeg
        「15 秒没有画面」）。统一由 pigapi 拉流，这里只当订阅者。
        也不用 ffmpeg 读这条长连接——它会把 multipart 流当成提前结束。
        """
        cv2 = _ensure_cv2()
        backoff = 2.0
        while not self.stop.is_set():
            err = ""
            try:
                print(f"[stream] 订阅后台 MJPEG {self.source.split('?')[0]}", flush=True)
                self.online = True
                self.last_read = time.monotonic()
                backoff = 2.0
                last_keep = 0.0
                buf = b""
                req = urllib.request.Request(self.source, headers={"Cache-Control": "no-store"})
                with urllib.request.urlopen(req, timeout=10) as resp:
                    while not self.stop.is_set():
                        chunk = resp.read(8192)
                        if not chunk:
                            raise RuntimeError("MJPEG 连接被关闭")
                        self.last_read = time.monotonic()
                        buf += chunk
                        while True:
                            s = buf.find(b"\xff\xd8")
                            if s < 0:
                                buf = buf[-1:] if buf.endswith(b"\xff") else b""
                                break
                            eo = buf.find(b"\xff\xd9", s + 2)
                            if eo < 0:
                                buf = buf[s:]
                                break
                            jpg = buf[s:eo + 2]
                            buf = buf[eo + 2:]
                            if len(jpg) <= 200:
                                continue
                            self.frames_read += 1
                            now = time.monotonic()
                            if self.every_sec > 0 and last_keep and (now - last_keep) < self.every_sec:
                                continue
                            frame = cv2.imdecode(np.frombuffer(jpg, np.uint8), cv2.IMREAD_COLOR)
                            if frame is None:
                                continue
                            last_keep = now
                            if disk_free_mb(self.cache_dir) < self.min_free_mb:
                                print("[disk] 剩余空间不足，停止采集", flush=True)
                                self.stop.set()
                                del frame
                                break
                            n = self._next_seq()
                            try:
                                save_compressed_jpg(frame, cache_path(self.cache_dir, n),
                                                    self.max_width, self.jpeg_quality)
                            except Exception as e:  # noqa: BLE001
                                del frame
                                if is_disk_full(e):
                                    self.stop.set()
                                    break
                                continue
                            del frame
                            self.frames_saved += 1
                            self._drop_backlog()
                            self.seq_q.put(n)
            except Exception as e:  # noqa: BLE001
                err = f"{type(e).__name__}: {e}"
            finally:
                self.online = False
            if self.stop.is_set():
                break
            self.reconnects += 1
            print(f"[stream] MJPEG 断开（{err}），{backoff:.0f}s 后重连", flush=True)
            self.stop.wait(backoff)
            backoff = min(backoff * 2, 30.0)


# --------------------------------------------------------------------- 热成像
def derive_thermal_source(source: str) -> str:
    """从可见光地址推出同一台双光机的热成像地址。

    大华双光机：channel=1 是可见光，channel=2 是热成像。热成像的辅码流是
    hevc 352×288（太小，糊成一片），所以 subtype 一律钉成 0（主码流）。
    """
    s = str(source or "")
    if "channel=1" not in s:
        return ""
    ir = s.replace("channel=1", "channel=2", 1)
    ir = re.sub(r"subtype=\d+", "subtype=0", ir)
    return ir


def analyze_thermal(frame, min_area_pct: float = DEFAULT_IR_MIN_AREA_PCT) -> dict:
    """在热成像帧上算「热区占比 / 热团个数」，毫秒级，不经过模型。

    伪彩是铁红（ironbow）：冷→紫黑，热→橙黄→白，绿通道随温度单调上升，
    所以用 G 通道当温度代理，比灰度更不容易被暗背景干扰。阈值用 Otsu 自适应，
    再兜一个下限——没有一点热源的冷画面上 Otsu 会把阈值压得很低，把整幅算成热区。
    """
    cv2 = _ensure_cv2()
    h, w = frame.shape[:2]
    small = frame
    if w > 960:
        small = cv2.resize(frame, (960, max(1, int(round(h * 960.0 / w)))), interpolation=cv2.INTER_AREA)
    hot = cv2.GaussianBlur(small[:, :, 1], (5, 5), 0)
    thr, _ = cv2.threshold(hot, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
    thr = int(max(thr, 90))
    mask = (hot >= thr).astype(np.uint8)
    hh, ww = mask.shape
    total = float(hh * ww)
    n, _lab, st, _ = cv2.connectedComponentsWithStats(mask, 8)

    blobs = []
    for i in range(1, n):
        area = int(st[i, cv2.CC_STAT_AREA])
        pct = area * 100.0 / total
        if pct < min_area_pct:
            continue          # OSD 时间戳、压缩噪点
        blobs.append({"area": area, "pct": round(pct, 2),
                      "x": int(st[i, cv2.CC_STAT_LEFT]), "y": int(st[i, cv2.CC_STAT_TOP]),
                      "w": int(st[i, cv2.CC_STAT_WIDTH]), "h": int(st[i, cv2.CC_STAT_HEIGHT])})
    blobs.sort(key=lambda b: b["area"], reverse=True)

    # 最大的那团通常是母猪（占画面 5% 以上）；其余中小热团才对应仔猪。
    # 「几团」比「几头」保守：贴在一起的仔猪会连成一团，所以只在 UI 上标成估算。
    body_small = [b for b in blobs[1:] if 0.05 <= b["pct"] <= 4.0] if blobs else []
    hot_pct = round(float(mask.mean()) * 100.0, 2)
    return {
        "hot_pct": hot_pct,
        "blobs": len(blobs),
        "body_small": len(body_small),
        "max_pct": blobs[0]["pct"] if blobs else 0.0,
        "alive": bool(blobs) and hot_pct >= 0.5,
        "threshold": thr,
        "size": f"{ww}x{hh}",
    }


class ThermalGrabber(threading.Thread):
    """热成像副路：拉一路热成像、自己算热指标，不排队、不进 VLM。

    只保留「最新一帧的指标 + 一张 latest.jpg」，所以无论推理多慢，
    热成像看到的一定是当下。通道取不到（单光机）就降级，不影响主路分析。

    两种地址都支持：
      rtsp://…channel=2        直接连摄像机（这台双光机的热成像通道只吃一路会话，
                               后台页面同时在放热成像时不要用这个，会互相抢）
      http://127.0.0.1:8090/…  订阅后台已经拉好的 MJPEG（推荐：一路会话，页面和 AI 共用）
    """

    def __init__(self, source: str, cache_dir: Path, stop: threading.Event, every_sec: float,
                 min_area_pct: float = DEFAULT_IR_MIN_AREA_PCT, stall_sec: float = DEFAULT_STALL_SEC,
                 fail_limit: int = DEFAULT_IR_FAIL_LIMIT):
        super().__init__(daemon=True)
        self.source, self.cache_dir, self.stop = source, cache_dir, stop
        self.is_http = str(source).startswith(("http://", "https://"))
        self.every_sec = max(0.2, every_sec)
        self.min_area_pct = min_area_pct
        self.stall_sec = stall_sec
        self.fail_limit = fail_limit
        self.metrics: dict = {}
        self.last_ts = 0.0
        self.online = False
        self.reconnects = 0
        self.frames = 0
        self.analyzed = 0
        self.fails = 0
        self.disabled = False
        self.last_error = ""
        self.last_read = time.monotonic()

    def _watchdog(self, cap, session_end: threading.Event) -> None:
        while not session_end.wait(1.0):
            if self.stop.is_set():
                return
            if time.monotonic() - self.last_read > self.stall_sec:
                print("[ir] 长时间没有新帧，强制重连", flush=True)
                try:
                    cap.release()
                except Exception:  # noqa: BLE001
                    pass
                return

    def snapshot(self) -> dict:
        """给分析线程/status.json 用的一份快照，带数据新鲜度。"""
        age = round(time.time() - self.last_ts, 1) if self.last_ts else None
        return {
            "source": self.source,
            "online": self.online,
            "disabled": self.disabled,
            "reconnects": self.reconnects,
            "analyzed": self.analyzed,
            "age_s": age,
            "metrics": dict(self.metrics),
            "error": self.last_error,
        }

    def _keep(self, frame) -> None:
        """算指标 + 落一张 latest.jpg。任何异常都只影响这一帧。"""
        cv2 = _ensure_cv2()
        try:
            self.metrics = analyze_thermal(frame, self.min_area_pct)
            self.metrics["at"] = time.strftime("%H:%M:%S")
            self.last_ts = time.time()
            self.analyzed += 1
            self.fails = 0
            if self.disabled:
                self.disabled = False
                print("[ir] 热成像恢复，回到双光模式", flush=True)
            latest = self.cache_dir / "latest.jpg"
            try:
                cv2.imwrite(str(latest.with_suffix(".tmp.jpg")), frame,
                            [int(cv2.IMWRITE_JPEG_QUALITY), 80])
                latest.with_suffix(".tmp.jpg").replace(latest)
            except OSError:
                pass
        except Exception as e:  # noqa: BLE001
            self.last_error = f"{type(e).__name__}: {e}"

    def _run_http(self) -> None:
        """订阅后台的 MJPEG。不走 ffmpeg（它读我们这种长连接会认为流提前结束）。"""
        cv2 = _ensure_cv2()
        backoff = 1.0
        while not self.stop.is_set():
            err = ""
            try:
                self.online = True
                self.last_read = time.monotonic()
                print(f"[ir] 订阅后台热成像 MJPEG {self.source.split('?')[0]}", flush=True)
                backoff = 1.0
                last_keep = 0.0
                buf = b""
                req = urllib.request.Request(self.source, headers={"Cache-Control": "no-store"})
                with urllib.request.urlopen(req, timeout=10) as resp:
                    while not self.stop.is_set():
                        chunk = resp.read(8192)
                        if not chunk:
                            raise RuntimeError("MJPEG 连接被关闭")
                        self.last_read = time.monotonic()
                        buf += chunk
                        while True:
                            s = buf.find(b"\xff\xd8")
                            if s < 0:
                                buf = buf[-1:] if buf.endswith(b"\xff") else b""
                                break
                            eo = buf.find(b"\xff\xd9", s + 2)
                            if eo < 0:
                                buf = buf[s:]
                                break
                            jpg = buf[s:eo + 2]
                            buf = buf[eo + 2:]
                            if len(jpg) <= 200:
                                continue
                            self.frames += 1
                            now = time.monotonic()
                            if now - last_keep < self.every_sec:
                                continue
                            frame = cv2.imdecode(np.frombuffer(jpg, np.uint8), cv2.IMREAD_COLOR)
                            if frame is None:
                                continue
                            last_keep = now
                            self._keep(frame)
                            del frame
            except Exception as e:  # noqa: BLE001
                err = f"{type(e).__name__}: {e}"
                self.last_error = err
            finally:
                self.online = False
            if self.stop.is_set():
                break
            self.reconnects += 1
            self.fails += 1
            if self.fails in (1, self.fail_limit):
                print(f"[ir] MJPEG 断开（{err}），退避重连（累计 {self.reconnects} 次）", flush=True)
            self.stop.wait(min(backoff, 30.0))
            backoff = min(backoff * 2, 30.0)

    def run(self) -> None:
        if self.is_http:
            self._run_http()
            return
        cv2 = _ensure_cv2()
        backoff = 1.0
        while not self.stop.is_set():
            cap = None
            session_end = threading.Event()
            try:
                cap = open_capture(self.source)
                self.online = True
                self.last_read = time.monotonic()
                if self.reconnects:
                    print(f"[ir] 热成像已重新连上（累计重连 {self.reconnects} 次）", flush=True)
                else:
                    print(f"[ir] 热成像已连上 {self.source}", flush=True)
                backoff = 1.0
                threading.Thread(target=self._watchdog, args=(cap, session_end), daemon=True).start()
                last_keep = 0.0
                while not self.stop.is_set():
                    if not cap.grab():
                        print("[ir] 读帧失败，准备重连", flush=True)
                        break
                    self.last_read = time.monotonic()
                    self.frames += 1
                    now = time.monotonic()
                    if self.every_sec > 0 and (now - last_keep) < self.every_sec:
                        continue
                    ok, frame = cap.retrieve()
                    if not ok or frame is None:
                        del frame
                        continue
                    last_keep = now
                    self._keep(frame)
                    del frame
            except Exception as e:  # noqa: BLE001
                self.last_error = f"{type(e).__name__}: {e}"
                if not self.stop.is_set():
                    print(f"[ir] 热成像连接异常: {self.last_error}", flush=True)
            finally:
                self.online = False
                session_end.set()
                if cap is not None:
                    cap.release()
            if self.stop.is_set():
                break

            self.reconnects += 1
            self.fails += 1
            if self.fails == self.fail_limit and not self.disabled:
                self.disabled = True
                print(f"[ir] 热成像连续 {self.fails} 次连不上，降级为单光（每 60s 重试一次）", flush=True)
            wait = min(backoff, 60.0) if self.disabled else backoff
            self.stop.wait(wait)
            backoff = min(backoff * 2, 60.0)


# --------------------------------------------------------------------- 推理
class Qwen3VLAnalyzer:
    def __init__(self, model_id: str, api_base: str = DEFAULT_API_BASE, max_new_tokens: int = 96,
                 prompt: str = "", timeout: float = 180.0):
        from openai import OpenAI
        print(f"connecting to VL API at {api_base} ...", flush=True)
        self.client = OpenAI(base_url=api_base, api_key="EMPTY", timeout=timeout, max_retries=0)
        self.model_id = model_id
        self.max_new_tokens = max_new_tokens
        self.prompt = prompt
        try:
            ids = [m.id for m in self.client.models.list().data]
            print(f"API client ready. models={ids}", flush=True)
            if ids and model_id not in ids:
                print(f"[warn] --model {model_id} 不在服务返回的模型列表里，可能报 404", flush=True)
        except Exception as e:  # noqa: BLE001
            print(f"API client ready（模型列表获取失败: {type(e).__name__}: {e}）", flush=True)

    @staticmethod
    def _img_to_b64(img: Image.Image) -> str:
        buffered = BytesIO()
        img.save(buffered, format="JPEG", quality=85)
        return base64.b64encode(buffered.getvalue()).decode()

    def analyze_frame(self, img: Image.Image) -> str:
        b64 = self._img_to_b64(img)
        messages = [{
            "role": "user",
            "content": [
                {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}},
                {"type": "text", "text": self.prompt},
            ],
        }]
        resp = self.client.chat.completions.create(
            model=self.model_id, messages=messages, max_tokens=self.max_new_tokens, temperature=0.0,
            extra_body={"chat_template_kwargs": {"enable_thinking": False}},
        )
        return (resp.choices[0].message.content or "").strip()


def parse_result(text: str) -> dict:
    """兼容紧凑版(s/n/d/c)、完整版(stage/piglet_count...)、以及竖线兜底格式。"""
    t = (text or "").strip()
    t = re.sub(r"^```(?:json)?\s*|\s*```$", "", t, flags=re.M).strip()
    data = None
    try:
        data = json.loads(t)
    except Exception:  # noqa: BLE001
        m = re.search(r"\{.*\}", t, flags=re.S)
        if m:
            try:
                data = json.loads(m.group(0))
            except Exception:  # noqa: BLE001
                data = None

    def _flag(v) -> bool:
        if isinstance(v, bool):
            return v
        if isinstance(v, (int, float)):
            return v != 0
        if isinstance(v, str):
            return v.strip().lower() in {"1", "true", "yes", "是"}
        return False

    def _int(v) -> int:
        try:
            return int(float(v))
        except Exception:  # noqa: BLE001
            m = re.search(r"\d+", str(v))
            return int(m.group(0)) if m else 0

    if isinstance(data, dict):
        stage = data.get("stage", data.get("s", "未知"))
        count = data.get("piglet_count", data.get("n", data.get("count", 0)))
        dystocia = data.get("dystocia", data.get("d", False))
        crushed = data.get("crushed_piglet", data.get("c", data.get("crushed", False)))
        return {"stage": str(stage).strip() or "未知", "piglet_count": _int(count),
                "dystocia": _flag(dystocia), "crushed_piglet": _flag(crushed), "parsed": True}

    m = re.search(r"(产前|努责|产出中|休息|未知)\s*[|｜,，\s]\s*(\d+)\s*[|｜,，\s]\s*([01])?\s*[|｜,，\s]\s*([01])?", t)
    if m:
        return {"stage": m.group(1), "piglet_count": int(m.group(2)),
                "dystocia": m.group(3) == "1", "crushed_piglet": m.group(4) == "1", "parsed": False}

    return {"stage": "未知", "piglet_count": 0, "dystocia": False, "crushed_piglet": False, "parsed": False}


# --------------------------------------------------------------------- 运行
def object_prefix(source: str) -> str:
    """MinIO 前缀。双光机地址是 /cam/realmonitor?channel=1&subtype=0 这种，
    直接取最后一段会得到带 ? & 的目录名，这里按通道号规整成 cam_ch1 / cam_ch2。"""
    s = str(source or "")
    m = re.search(r"[?&]channel=(\d+)", s)
    if m:
        return f"cam_ch{m.group(1)}"
    return guess_prefix(s)


class Runtime:
    def __init__(self, args):
        self.args = args
        self.out_dir = Path(args.out_dir)
        self.cache_dir = self.out_dir / "cache"
        self.images_dir = self.out_dir / "images"
        self.retry_dir = self.out_dir / "retry"
        self.ir_dir = self.out_dir / "cache_ir"
        for d in (self.cache_dir, self.images_dir, self.retry_dir, self.ir_dir):
            d.mkdir(parents=True, exist_ok=True)
        self.log_path = self.out_dir / "analysis.log"
        self.status_path = self.out_dir / "status.json"
        self.latest_path = self.out_dir / "latest.jpg"
        self.sink = MinioSink(
            endpoint=getattr(args, "minio_endpoint", ""),
            access_key=getattr(args, "minio_access_key", ""),
            secret_key=getattr(args, "minio_secret_key", ""),
            bucket=getattr(args, "minio_bucket", DEFAULT_BUCKET),
            prefix=getattr(args, "minio_prefix", "") or object_prefix(args.source),
            secure=getattr(args, "minio_secure", None),
            public_read=not getattr(args, "minio_private", False),
        )
        if self.sink.enabled:
            print(f"[minio] 目标 {self.sink.host} bucket={self.sink.bucket} "
                  f"prefix={self.sink.prefix}", flush=True)
        else:
            print("[minio] 未配置 endpoint/access-key/secret-key，仅落本地", flush=True)

        self.stop = threading.Event()
        self.lock = threading.Lock()
        self.count = 0
        self.fail = 0
        self.unparsed = 0
        self.lat_sum = 0.0
        self.started = time.time()
        self.alert_ts = {"dystocia": 0.0, "crushed_piglet": 0.0}
        self.last = {}
        # 热成像副路的引用（run_loop 里挂上），以及热团数量的短历史，用来发现「热源消失」
        self.ir: Optional[ThermalGrabber] = None
        self.ir_hist: list[float] = []
        self.ir_alert_ts = 0.0

    # ---------------------------------------------------------- 热成像证据
    def thermal_evidence(self, max_age_s: float = 30.0) -> Optional[dict]:
        """取热成像最新指标；数据过旧（副路断了）就当没有，不拿旧结论下判断。"""
        if self.ir is None:
            return None
        snap = self.ir.snapshot()
        age = snap.get("age_s")
        if age is None or age > max_age_s:
            return None
        m = snap.get("metrics") or {}
        if not m:
            return None
        return {"hot_pct": m.get("hot_pct"), "blobs": m.get("blobs"),
                "body_small": m.get("body_small"), "max_pct": m.get("max_pct"),
                "alive": m.get("alive"), "size": m.get("size"), "age_s": age}

    def thermal_drop(self, thermal: Optional[dict], night: bool) -> Optional[int]:
        """热团骤减 → 疑似仔猪被压（体热被母体挡住，热成像上会「消失」）。

        单帧抖动不作数：至少要有 4 帧历史，且比前 3 帧的中位数少 2 团以上，
        并且发生在夜间或画面里已经一个热团都不剩的时候，才认。
        """
        if not thermal:
            return None
        cur = int(thermal.get("body_small") or 0)
        self.ir_hist.append(cur)
        self.ir_hist = self.ir_hist[-6:]
        if len(self.ir_hist) < 4 or not thermal.get("blobs"):
            return None
        prev = sorted(self.ir_hist[-4:-1])
        base = prev[len(prev) // 2]
        lost = base - cur
        if lost >= 2 and (night or cur == 0):
            # 同一批热团只报一次，冷却时间跟难产/压仔告警一致
            now = time.time()
            if now - self.ir_alert_ts >= self.args.alert_interval:
                self.ir_alert_ts = now
                return lost
        return None

    def write_status(self, grabber: Optional[StreamGrabber] = None, **extra) -> None:
        with self.lock:
            payload = {
                "updated": time.strftime("%Y-%m-%d %H:%M:%S"),
                "uptime_s": round(time.time() - self.started, 1),
                "source": getattr(self.args, "source_label", "") or self.args.source,
                "model": self.args.model,
                "api_base": self.args.api_base,
                "prompt": self.args.prompt,
                "every_sec": self.args.every_sec,
                "analyzed": self.count,
                "failed": self.fail,
                "avg_latency_s": round(self.lat_sum / self.count, 2) if self.count else None,
                "last": self.last,
                "minio": self.sink.summary(),
            }
            if grabber is not None:
                payload["stream"] = {
                    "online": grabber.online,
                    "reconnects": grabber.reconnects,
                    "frames_read": grabber.frames_read,
                    "frames_saved": grabber.frames_saved,
                    "frames_dropped": grabber.frames_dropped,
                    "queue": grabber.seq_q.qsize(),
                    "idle_s": round(time.monotonic() - grabber.last_read, 1),
                }
            ir_snap = self.ir.snapshot() if self.ir is not None else None
            payload["thermal_source"] = self.args.source_thermal or ""
            payload["thermal"] = ir_snap.get("metrics") if ir_snap else None
            payload["stream_ir"] = ir_snap
            payload["night"] = bool(self.last.get("night"))
            payload.update(extra)
            tmp = self.status_path.with_suffix(".json.tmp")
            try:
                tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
                tmp.replace(self.status_path)
            except Exception:  # noqa: BLE001
                pass

    def should_alert(self, kind: str) -> bool:
        now = time.time()
        if now - self.alert_ts.get(kind, 0.0) >= self.args.alert_interval:
            self.alert_ts[kind] = now
            return True
        return False

    def write_retry(self, seq: int, result: dict) -> None:
        """上传失败时把结果留底，下次启动按帧号补传，保证图和结论成对。"""
        try:
            (self.retry_dir / f"{seq:06d}.json").write_text(
                json.dumps(result, ensure_ascii=False, indent=1), encoding="utf-8")
        except OSError:
            pass


def prune_images(rt: Runtime) -> None:
    keep = rt.args.keep_images
    if keep <= 0:
        return
    files = sorted(rt.images_dir.glob("*.jpg"))
    over = len(files) - keep
    if over <= 0:
        return
    for p in files[:over]:
        try:
            p.unlink(missing_ok=True)
        except OSError:
            pass
    print(f"[disk] 已清理最旧的 {over} 张结果图（保留 {keep} 张）", flush=True)


def retry_pending(rt: Runtime) -> int:
    """补传上次因断网没上传成功的帧。对应本地图已被清理的就直接放弃。"""
    files = sorted(rt.retry_dir.glob("*.json"))
    if not files:
        return 0
    if not rt.sink.enabled:
        print(f"[minio] 有 {len(files)} 帧待补传，但本次未配置 MinIO，跳过", flush=True)
        return 0

    ok = 0
    for p in files:
        try:
            result = json.loads(p.read_text(encoding="utf-8"))
            seq = int(result.get("seq") or p.stem)
        except Exception:  # noqa: BLE001
            p.unlink(missing_ok=True)
            continue
        img = rt.images_dir / f"{seq:06d}.jpg"
        if not img.exists():
            p.unlink(missing_ok=True)
            print(f"[minio] 第{seq}帧待补传，但本地图已清理，放弃", flush=True)
            continue
        if rt.sink.upload_frame(seq, img, result):
            p.unlink(missing_ok=True)
            ok += 1
        else:
            print("[minio] 补传中断，剩下的下次启动再试", flush=True)
            break
    if ok:
        print(f"[minio] 补传完成 {ok}/{len(files)} 帧", flush=True)
    return ok


def label_one(rt: Runtime, analyzer: Qwen3VLAnalyzer, seq: int, prompt: str) -> None:
    cache_dir, images_dir = rt.cache_dir, rt.images_dir
    stem = f"{seq:06d}"
    pending_path = cache_path(cache_dir, seq)
    dest_img = images_dir / f"{stem}.jpg"

    if dest_img.exists():
        pending_path.unlink(missing_ok=True)
        return

    src = pending_path if pending_path.exists() else dest_img
    if not src.exists():
        return

    args = rt.args
    img = Image.open(src).convert("RGB")
    try:
        # 先量可见光亮度：夜里画面一片黑，模型只能吐「未知 / 0 头」，
        # 这时候真正能看到猪的是热成像，下面据此决定要不要按「夜间」解读。
        night = False
        try:
            night = ImageStat.Stat(img.convert("L")).mean[0] < args.night_luma
        except Exception:  # noqa: BLE001
            night = False

        t0 = time.time()
        raw = analyzer.analyze_frame(img)
        latency = time.time() - t0

        r = parse_result(raw)
        stage, count = r["stage"], r["piglet_count"]
        dystocia, crushed = r["dystocia"], r["crushed_piglet"]

        thermal = rt.thermal_evidence(max_age_s=max(30.0, args.every_sec * 4))
        lost = rt.thermal_drop(thermal, night)
        if lost and not crushed:
            crushed = True           # 热源成片消失，按压仔处理（VLM 单靠可见光看不出来）

        alerts = []
        if dystocia:
            alerts.append("🚨[难产]")
        if crushed:
            alerts.append("🚨[压仔·热源消失]" if lost and not r["crushed_piglet"] else "🚨[压仔]")
        alert_str = " ".join(alerts)

        # 夜间兜底只做「活体判断」，不改写头数：可见光判头数、热成像判活体，
        # 两套数字各说各的，不能互相污染（头数会进产程统计，错一次就是永久错）。
        ir_note = ""
        if thermal:
            ir_note = f" · 热源{thermal.get('blobs') or 0}团/热区{thermal.get('hot_pct')}%"
            if night:
                ir_note += "（夜间·热成像判活体）" if thermal.get("alive") else "（夜间·未检出活体）"
        text = f"{alert_str} 阶段:{stage} 仔猪:{count}头{ir_note}".strip()

        print(f"【检测结果】第{seq}帧：{text}（{latency:.2f}s）", flush=True)

        if (dystocia or crushed) and args.feishu_webhook:
            kinds = [k for k, v in (("dystocia", dystocia), ("crushed_piglet", crushed)) if v]
            if any(rt.should_alert(k) for k in kinds):
                extra = f"\n热成像：热源 {thermal.get('blobs')} 团，热区 {thermal.get('hot_pct')}%（此前更多，判为热源消失）" \
                    if (lost and thermal) else ""
                push_feishu(args.feishu_webhook,
                            f"🚨 产房警报 🚨\n第{seq}帧\n{text}{extra}\n请立即人工干预！")

        push_http(args.push_url, {
            "seq": seq, "stage": stage, "piglet_count": count,
            "dystocia": dystocia, "crushed_piglet": crushed,
            "alert": alert_str, "text": text,
            "night": night, "thermal": thermal,
            "time": time.strftime("%H:%M:%S"), "ts": time.time(),
            "latency_s": round(latency, 2),
        })

        # 图先落到最终位置，再上传：MinIO 上的对象与 images/ 下的本地文件是同一份字节
        if pending_path.exists():
            pending_path.replace(dest_img)

        result = {
            "seq": seq,
            "frame": f"{seq:06d}",
            "stage": stage,
            "piglet_count": count,
            "dystocia": dystocia,
            "crushed_piglet": crushed,
            "text": text,
            "night": night,
            "thermal": thermal,
            "source": args.source,
            "model": args.model,
            "analyzed_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "ts": round(time.time(), 3),
            "latency_s": round(latency, 2),
        }
        obj = rt.sink.upload_frame(seq, dest_img, result)
        if obj is None and rt.sink.enabled:
            rt.write_retry(seq, result)      # 断网时留底，下次启动补传

        key_suffix = f" | minio={obj['bucket']}/{obj['image']}" if obj else ""
        with rt.log_path.open("a", encoding="utf-8") as f:
            f.write(f"第{seq}帧 {text}{key_suffix}\n")

        rt.count += 1
        rt.lat_sum += latency
        if not r["parsed"]:
            rt.unparsed += 1
        rt.last = {"seq": seq, "stage": stage, "piglet_count": count,
                   "dystocia": dystocia, "crushed_piglet": crushed,
                   "latency_s": round(latency, 2), "text": text,
                   "night": night, "thermal": thermal,
                   "minio": obj["image"] if obj else ""}
        try:
            shutil.copyfile(dest_img, rt.latest_path)
        except OSError:
            pass
        if rt.count % 50 == 0:
            prune_images(rt)
    finally:
        img.close()
        del img


def run_loop(args) -> int:
    rt = Runtime(args)
    seq0 = 0
    seq_q: "queue.Queue[int]" = queue.Queue()
    with os.scandir(rt.cache_dir) as it:
        for ent in it:
            if not ent.is_file() or not ent.name.endswith(".jpg"):
                continue
            stem = os.path.splitext(ent.name)[0]
            if stem.isdigit():
                seq_q.put(int(stem))
                seq0 = max(seq0, int(stem))

    # 断点号必须同时看 images/：否则重启后 cache 为空，编号从 000001 重来，
    # 而 000001 已存在于 images/，label_one 会把它当作"已处理"直接删掉，导致一帧都分析不出来。
    with os.scandir(rt.images_dir) as it:
        for ent in it:
            if not ent.is_file() or not ent.name.endswith(".jpg"):
                continue
            stem = os.path.splitext(ent.name)[0]
            if stem.isdigit():
                seq0 = max(seq0, int(stem))

    prompt_file = os.path.join(args.out_dir, 'prompt.txt')
    active_file = os.path.join(args.out_dir, 'active_prompt.txt')
    _active_cache = {'t': None}

    def _write_active(text: str) -> None:
        """把当前真正在用的提示词写出去，后台「查看提示词」读的就是它。"""
        if _active_cache['t'] == text:
            return
        _active_cache['t'] = text
        try:
            with open(active_file, 'w', encoding='utf-8') as f:
                f.write(text)
        except OSError:
            pass

    def current_prompt() -> str:
        """提示词以 prompt.txt 为准：后台改完立即生效，不必重启流水线。"""
        try:
            if os.path.isfile(prompt_file):
                with open(prompt_file, encoding='utf-8') as f:
                    t = f.read().strip()
                if t:
                    _write_active(t)
                    return t
        except OSError:
            pass
        d = PROMPTS[args.prompt]
        _write_active(d)
        return d

    prompt = current_prompt()
    analyzer = Qwen3VLAnalyzer(args.model, api_base=args.api_base,
                               max_new_tokens=args.max_new_tokens, prompt=prompt)

    grabber = StreamGrabber(
        source=args.source, cache_dir=rt.cache_dir, seq_q=seq_q, seq_start=seq0, stop=rt.stop,
        every_sec=args.every_sec, max_width=args.max_width, jpeg_quality=args.jpeg_quality,
        min_free_mb=args.min_free_mb, max_backlog=args.max_backlog, stall_sec=args.stall_sec,
    )
    grabber.start()

    # 热成像副路：同一台双光机的 channel=2。取不到就退化成单光，主路照常跑。
    if args.source_thermal:
        rt.ir = ThermalGrabber(source=args.source_thermal, cache_dir=rt.ir_dir, stop=rt.stop,
                               every_sec=max(1.0, args.every_sec / 2.0),
                               min_area_pct=args.ir_min_area_pct, stall_sec=args.stall_sec)
        rt.ir.start()
        print(f"[ir] 热成像副路已启动 {args.source_thermal}", flush=True)
    else:
        print("[ir] 没配热成像地址，按单光运行", flush=True)

    retry_pending(rt)          # 先把上次断网欠的帧补传掉，再开始处理新帧

    def _stop(sig, _frm):
        print(f"\n[run] 收到信号 {sig}，准备退出…", flush=True)
        rt.stop.set()

    for s in (signal.SIGINT, signal.SIGTERM):
        try:
            signal.signal(s, _stop)
        except Exception:  # noqa: BLE001
            pass

    deadline = time.time() + args.duration if args.duration > 0 else None
    if seq0:
        print(f"[run] 断点续跑：cache 里有历史帧，从第 {seq0 + 1} 帧继续", flush=True)
    print(f"[run] 输出目录 {rt.out_dir} | 每 {args.every_sec}s 抽一帧 | 提示词 {args.prompt}", flush=True)

    last_status = 0.0
    attempts: dict = {}
    try:
        while not rt.stop.is_set():
            if deadline and time.time() > deadline:
                print(f"[run] 达到 --duration {args.duration}s，退出", flush=True)
                break
            if args.max_frames and rt.count >= args.max_frames:
                print(f"[run] 已分析 {rt.count} 帧，达到 --max-frames，退出", flush=True)
                break
            try:
                seq = seq_q.get(timeout=1.0)
            except queue.Empty:
                if time.monotonic() - last_status > 5:
                    rt.write_status(grabber)
                    last_status = time.monotonic()
                continue
            try:
                label_one(rt, analyzer, seq, current_prompt())
                rt.write_status(grabber)
                last_status = time.monotonic()
            except Exception as e:  # noqa: BLE001
                if is_disk_full(e):
                    print("[disk] 磁盘写满，停止", flush=True)
                    break
                rt.fail += 1
                print(f"[label] error {seq:06d}: {type(e).__name__}: {e}", flush=True)
                attempts[seq] = attempts.get(seq, 0) + 1
                if attempts[seq] <= args.max_fail:
                    seq_q.put(seq)
                    time.sleep(1.0)
                else:
                    cache_path(rt.cache_dir, seq).unlink(missing_ok=True)
                    print(f"[label] 第{seq}帧重试 {args.max_fail} 次仍失败，丢弃", flush=True)
    finally:
        rt.stop.set()
        grabber.join(timeout=3.0)
        if rt.ir is not None:
            rt.ir.join(timeout=2.0)
        rt.write_status(grabber, stopped=True)
        print(f"[run] 结束：分析 {rt.count} 帧，失败 {rt.fail} 次，"
              f"平均 {rt.lat_sum / rt.count:.2f}s/帧" if rt.count else "[run] 结束：没有产出任何结果", flush=True)
    return 0


def parse_args(argv=None):
    p = argparse.ArgumentParser(description="RTSP/视频 → 抽帧 → Qwen3-VL → 落盘（在线监控增强版）")
    p.add_argument("--source", default=DEFAULT_SOURCE, help="RTSP 地址或本地视频路径（可见光主路）")
    p.add_argument("--source-label", default="",
                   help="页面「视频源」要显示的真实地址；AI 走本机 MJPEG 反代时用它保留摄像头 RTSP")
    p.add_argument("--source-thermal", default=os.environ.get("PIG_IR_SOURCE", ""),
                   help="热成像 RTSP 地址；留空且主路带 channel=1 时自动换成 channel=2（subtype=0）")
    p.add_argument("--night-luma", type=float, default=DEFAULT_NIGHT_LUMA,
                   help="可见光平均亮度低于此值按「夜间」处理，用热成像判活体")
    p.add_argument("--ir-min-area-pct", type=float, default=DEFAULT_IR_MIN_AREA_PCT,
                   help="热团最小面积占比(%%)，低于它的当 OSD 文字/噪点丢掉")
    p.add_argument("--model", default=DEFAULT_MODEL, help="服务端 served-model-name")
    p.add_argument("--api-base", default=DEFAULT_API_BASE, help="OpenAI 兼容服务地址")
    p.add_argument("--prompt", default="compact", choices=sorted(PROMPTS), help="提示词版本")
    p.add_argument("--every-sec", type=float, default=DEFAULT_EVERY_SEC, help="抽帧间隔（秒）")
    p.add_argument("--max-new-tokens", type=int, default=DEFAULT_MAX_NEW_TOKENS)
    p.add_argument("--out-dir", default=DEFAULT_OUT_DIR)
    p.add_argument("--max-width", type=int, default=DEFAULT_MAX_WIDTH)
    p.add_argument("--jpeg-quality", type=int, default=DEFAULT_JPEG_QUALITY)
    p.add_argument("--min-free-mb", type=float, default=DEFAULT_MIN_FREE_MB)
    p.add_argument("--max-backlog", type=int, default=DEFAULT_MAX_BACKLOG,
                   help="允许积压的帧数，0=只保留最新，<0=不丢帧（文件源自动不丢）")
    p.add_argument("--keep-images", type=int, default=DEFAULT_KEEP_IMAGES, help="结果图保留张数，0=不清理")
    p.add_argument("--stall-sec", type=float, default=DEFAULT_STALL_SEC, help="断流判定阈值（秒）")
    p.add_argument("--alert-interval", type=float, default=DEFAULT_ALERT_INTERVAL,
                   help="同类告警最小间隔（秒），避免每帧刷飞书")
    p.add_argument("--feishu-webhook", default=os.environ.get("FEISHU_WEBHOOK", DEFAULT_FEISHU_WEBHOOK))
    p.add_argument("--push-url", default=DEFAULT_PUSH_URL)
    p.add_argument("--minio-endpoint", default=os.environ.get("MINIO_ENDPOINT", ""),
                   help="MinIO 地址，如 127.0.0.1:9000 或 http://host:9000；留空=只落本地")
    p.add_argument("--minio-access-key", default=os.environ.get("MINIO_ACCESS_KEY", ""))
    p.add_argument("--minio-secret-key", default=os.environ.get("MINIO_SECRET_KEY", ""))
    p.add_argument("--minio-bucket", default=os.environ.get("MINIO_BUCKET", DEFAULT_BUCKET))
    p.add_argument("--minio-prefix", default=os.environ.get("MINIO_PREFIX", ""),
                   help="对象前缀，默认取拉流地址最后一段（cam_ch1）")
    p.add_argument("--minio-secure", action="store_true", default=None,
                   help="强制用 https 连接（endpoint 写了 https:// 时无需指定）")
    p.add_argument("--minio-private", action="store_true",
                   help="不给 bucket 开匿名只读（默认开，便于直接贴图片 URL）")
    p.add_argument("--duration", type=float, default=0.0, help="运行多少秒后自动退出，0=一直跑")
    p.add_argument("--max-frames", type=int, default=0, help="分析多少帧后自动退出，0=不限制")
    p.add_argument("--max-fail", type=int, default=1, help="同一帧最多重试次数")
    args = p.parse_args(argv)
    if not args.source_thermal:
        args.source_thermal = derive_thermal_source(args.source)
    return args


if __name__ == "__main__":
    raise SystemExit(run_loop(parse_args()))
