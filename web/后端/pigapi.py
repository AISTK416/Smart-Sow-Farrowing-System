#!/usr/bin/env python3
"""pigapi.py — 智慧母猪分娩后台的数据接入服务

设计目标：零依赖（只用标准库），既能跑在 Windows 电脑上，也能直接跑在 EC5500 的
Jetson 上（那边已经有 python3，不用再装 node，不用 pip install）。

数据从哪来
----------
EC5500 上的 qwen3vl_stream/stream_analyze.py 每个分析帧都会把结果 POST 到
--push-url，payload 形如：

    {"seq": 118, "stage": "产出中", "piglet_count": 3,
     "dystocia": false, "crushed_piglet": false,
     "alert": "", "text": "阶段:产出中 仔猪:3头",
     "time": "18:11:05", "ts": 1763374265.12, "latency_s": 4.42}

所以只要这样启动那条管线即可，不用改它一行代码：

    python qwen3vl_stream/stream_analyze.py ... --push-url http://<本机>:8081/api/ingest

服务端负责把逐帧结果聚合成“四个核心问题”的答案、分娩事件、告警与看板数据。

启动
----
    python server/pigapi.py                      # 默认 0.0.0.0:8081
    python server/pigapi.py --port 8081 --latest-image "D:/qwen/qwen3vl/outputs/live/latest.jpg"

接口
----
    POST /api/ingest              接收单帧或多帧 {"records":[...]}
    GET  /api/health              存活探针
    GET  /api/dashboard           总览看板（指标卡/节奏图/四问/时间线/待处理告警）
    GET  /api/farrowing           分娩事件（四问 KPI + 事件表）
    GET  /api/alerts              告警列表
    POST /api/alerts/<id>/handle  标记告警已处理 {"handler":"张场长","note":"..."}
    GET  /api/live/status         管线运行状态
    GET  /api/live/latest.jpg     最新一帧原图
    GET  /api/frames              抽帧图片清单（数据集页用）
    GET  /api/sows                母猪档案（单栏试点，档案由流水线真实数据聚合）
    GET  /api/datasets            数据集清单（扫描 EC5500 outputs/ 下的真实抽帧目录）
    GET  /api/datasets/<name>/frames        某个数据集的抽帧清单
    GET  /api/datasets/<name>/frame/<file>  某个数据集的单张原图
    GET  /api/models              线上模型 + 推理服务探测 + 真实验收结果
    GET/POST /api/config          读取/下发判定阈值（结束静默、间隔预警、去重窗口等）

“档案 / 数据集 / 模型”三块的数据不靠前端编：档案来自流水线逐帧结果聚合，
数据集来自 D:/qwen/qwen3vl/outputs 下真实存在的目录与图片，模型页的延迟与
一致率来自 outputs/verify/summary.json（EC5500 上跑出来的验收记录）。

注意：验收的对照答案是 outputs/prelabel/analysis.log，而它的格式与流水线自己
写出的 analysis.log 完全一致——也就是说这份“预标注”是上一轮模型输出，不是人工
标注。所以 summary.json 里的 agreement 只能当“两轮模型一致率”，不能叫准确率。
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import json
import math
import mimetypes
import os
import queue
import re
import secrets
import shutil
import socket
import subprocess
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

# ---------------------------------------------------------------- 可调参数（判定阈值）
END_SILENCE_MIN = 45.0     # 连续多少分钟无新增仔猪 → 判定产程结束
GAP_WARN_MIN = 45.0        # 两胎间隔超过多少分钟 → 产程间歇延长告警
ALERT_DEDUPE_S = float(os.environ.get('ALERT_DEDUPE_S') or 300.0)  # 同类告警去重窗口
MAX_RECORDS = 20000        # 内存里最多保留的帧记录
SESSION_GAP_S = 3 * 3600   # 两条记录间隔超过 3 小时 → 认为进入新的一次产程
SAVE_MIN_INTERVAL_S = 2.0  # 落盘节流：两次写盘至少隔 2 秒（Jetson 的 SD 卡经不起每帧一写）
COUNT_JUMP_MAX = 3         # 单帧头数跳变超过这个数视为模型幻觉，需下一帧确认
MAX_BODY_BYTES = 4 * 1024 * 1024   # 单个请求体上限（一批帧足够，防打爆内存）

# ---------------------------------------------------------------- 本机录像开关 + MinIO 识别帧
RECORDER_STOP_NAME = 'recorder.stop'


def _recorder_state(store) -> dict:
    """本机分段录制的状态：开关（data/recorder.stop 不存在=开）+ 录制 ffmpeg 是否在跑。"""
    stop = store.data_dir / RECORDER_STOP_NAME
    enabled = not stop.exists()
    running = False
    try:
        out = subprocess.run(['pgrep', '-af', 'ffmpeg'], capture_output=True,
                             text=True, timeout=3).stdout or ''
        for line in out.splitlines():
            if 'recordings/' in line and '-f segment' in line:
                running = True
                break
    except Exception:  # noqa: BLE001
        pass
    seg = 600
    try:
        envp = store.data_dir.parent / 'recorder.env'
        for line in envp.read_text(encoding='utf-8').splitlines():
            if line.startswith('REC_SEG_S='):
                seg = int(line.split('=', 1)[1].strip() or seg)
    except Exception:  # noqa: BLE001
        pass
    err = ''
    if enabled and not running:
        err = '录制进程未在运行（可能正在重连）'
    return {'enabled': enabled, 'running': running, 'segmentSec': seg, 'error': err}


def _minio_conf() -> dict:
    conf = {
        'endpoint': os.environ.get('MINIO_ENDPOINT', '127.0.0.1:9000'),
        'access': os.environ.get('MINIO_ACCESS_KEY', ''),
        'secret': os.environ.get('MINIO_SECRET_KEY', ''),
        'bucket': os.environ.get('MINIO_BUCKET', 'pigcam'),
    }
    path = os.environ.get('MINIO_ENV_FILE') or '/home/edge/qwen3vl/minio.env'
    try:
        with open(path, encoding='utf-8') as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith('#') or '=' not in line:
                    continue
                k, v = line.split('=', 1)
                k, v = k.strip(), v.strip().strip('"').strip("'")
                key = {'MINIO_ENDPOINT': 'endpoint', 'MINIO_ACCESS_KEY': 'access',
                       'MINIO_SECRET_KEY': 'secret', 'MINIO_BUCKET': 'bucket'}.get(k)
                if key:
                    conf[key] = v
    except OSError:
        pass
    return conf


def _minio_list(prefix: str, delimiter: str = '', max_keys: int = 1000) -> dict:
    """S3 ListObjectsV2（SigV4，纯标准库）。只读本机 MinIO。"""
    import hashlib as _hl
    import hmac as _hm
    from urllib.parse import quote as _q
    from xml.etree import ElementTree as _ET

    conf = _minio_conf()
    endpoint = conf['endpoint'].replace('http://', '').replace('https://', '').strip('/')
    bucket = conf['bucket']
    keys, prefixes, token = [], [], ''
    for _ in range(12):
        params = [('list-type', '2'), ('max-keys', str(max_keys)), ('prefix', prefix)]
        if delimiter:
            params.append(('delimiter', delimiter))
        if token:
            params.append(('continuation-token', token))
        params.sort()
        qs = '&'.join(_q(k, safe='-_.~') + '=' + _q(v, safe='-_.~') for k, v in params)
        now = time.gmtime()
        amzdate = time.strftime('%Y%m%dT%H%M%SZ', now)
        datestamp = time.strftime('%Y%m%d', now)
        payload_hash = _hl.sha256(b'').hexdigest()
        canonical_uri = '/' + bucket
        canonical_headers = (f'host:{endpoint}\nx-amz-content-sha256:{payload_hash}'
                             f'\nx-amz-date:{amzdate}\n')
        signed = 'host;x-amz-content-sha256;x-amz-date'
        creq = '\n'.join(['GET', canonical_uri, qs, canonical_headers, signed, payload_hash])
        scope = f'{datestamp}/us-east-1/s3/aws4_request'
        sts = 'AWS4-HMAC-SHA256\n' + amzdate + '\n' + scope + '\n' + _hl.sha256(creq.encode()).hexdigest()

        def _sg(key: bytes, msg: str) -> bytes:
            return _hm.new(key, msg.encode(), _hl.sha256).digest()

        k = _sg(('AWS4' + conf['secret']).encode(), datestamp)
        k = _sg(k, 'us-east-1')
        k = _sg(k, 's3')
        k = _sg(k, 'aws4_request')
        sig = _hm.new(k, sts.encode(), _hl.sha256).hexdigest()
        auth = (f'AWS4-HMAC-SHA256 Credential={conf["access"]}/{scope}, '
                f'SignedHeaders={signed}, Signature={sig}')
        req = urllib.request.Request(
            f'http://{endpoint}{canonical_uri}?{qs}',
            headers={'Host': endpoint, 'x-amz-content-sha256': payload_hash,
                     'x-amz-date': amzdate, 'Authorization': auth})
        with urllib.request.urlopen(req, timeout=10) as resp:
            xml = resp.read()
        root = _ET.fromstring(xml)
        for e in root.iter():
            if not e.tag.endswith('Contents'):
                continue
            d = {ch.tag.split('}')[-1]: (ch.text or '') for ch in e}
            keys.append({'key': d.get('Key', ''), 'size': int(d.get('Size') or 0),
                         'mtime': d.get('LastModified', '')})
        for e in root.iter():
            if e.tag.endswith('CommonPrefixes'):
                for ch in e:
                    if ch.tag.endswith('Prefix') and ch.text:
                        prefixes.append(ch.text)
        truncated = any(e.tag.endswith('IsTruncated') and (e.text or '').lower() == 'true'
                        for e in root.iter())
        nxt = next((e.text for e in root.iter() if e.tag.endswith('NextContinuationToken')), '') or ''
        if not truncated or not nxt:
            break
        token = nxt
    return {'keys': keys, 'prefixes': prefixes}


MINIO_PREFIXES = ('live/', 'cam_ch1/')


def _minio_days() -> dict:
    # 帧对象有两个前缀：live/（当前 MJPEG 源抽帧）与 cam_ch1/（历史摄像头直连源）
    # 同一天可能两边都有，按日期合并去重，live 优先。
    found = {}
    last_err = None
    for pre in MINIO_PREFIXES:
        try:
            r = _minio_list(pre, delimiter='/')
        except Exception as e:  # noqa: BLE001
            last_err = e
            continue
        for pref in r['prefixes']:
            d = pref.rstrip('/').split('/')[-1]
            if re.match(r'^\d{4}-\d{2}-\d{2}$', d) and d not in found:
                found[d] = {'date': d, 'prefix': pre}
    if not found and last_err is not None:
        return {'ok': False, 'error': f'MinIO 查询失败：{last_err}', 'days': []}
    days = sorted(found.values(), key=lambda x: x['date'], reverse=True)
    return {'ok': True, 'days': days}


def _minio_frames(date: str, qs: dict) -> dict:
    if not re.match(r'^\d{4}-\d{2}-\d{2}$', date or ''):
        return {'ok': False, 'error': '日期格式应为 YYYY-MM-DD', 'items': [], 'total': 0}
    try:
        page = max(1, int((qs.get('page') or ['1'])[0]))
        size = max(1, min(120, int((qs.get('size') or ['48'])[0])))
    except (TypeError, ValueError):
        page, size = 1, 48
    keys = []
    last_err = None
    for pre in MINIO_PREFIXES:
        try:
            r = _minio_list(f'{pre}{date}/')
        except Exception as e:  # noqa: BLE001
            last_err = e
            continue
        keys += [k for k in r['keys'] if k['key'].lower().endswith('.jpg')]
    if not keys and last_err is not None:
        return {'ok': False, 'error': f'MinIO 查询失败：{last_err}', 'items': [], 'total': 0}
    keys.sort(key=lambda x: x['key'], reverse=True)
    total = len(keys)
    start = (page - 1) * size
    items = [{'key': k['key'], 'name': k['key'].rsplit('/', 1)[-1], 'size': k['size']}
             for k in keys[start:start + size]]
    return {'ok': True, 'date': date, 'total': total, 'page': page, 'size': size, 'items': items}


def _minio_object(key: str):
    from urllib.parse import quote as _q
    key = (key or '').strip().lstrip('/')
    if (not key.startswith(('cam_ch1/', 'live/')) or '..' in key or '\\' in key
            or not key.lower().endswith(('.jpg', '.json'))):
        return None, None
    conf = _minio_conf()
    endpoint = conf['endpoint'].replace('http://', '').replace('https://', '').strip('/')
    url = f'http://{endpoint}/{conf["bucket"]}/' + _q(key, safe='/')
    try:
        with urllib.request.urlopen(url, timeout=10) as resp:
            data = resp.read(8 * 1024 * 1024)
        ctype = 'image/jpeg' if key.lower().endswith('.jpg') else 'application/json; charset=utf-8'
        return data, ctype
    except Exception:  # noqa: BLE001
        return None, None


# ---------------------------------------------------------------- 产程事件识别记录（/api/birth-events）
# 每帧同步落一条：命中事件写 trigger=event，另外每 60 秒最多补一条 trigger=schedule 的定时记录。
BIRTH_EVENT_TRIGGERS = ('event', 'schedule')
BIRTH_EVENT_RESULTS = ('normal', 'abnormal')
BIRTH_EVENT_TYPES = (
    'first_piglet', 'new_piglet', 'farrowing_end', 'stage_shift',
    'dystocia', 'piglet_danger', 'interval_prolonged', 'labor_prolonged',
    'pipeline_stalled', 'count_jump', 'stage_unknown', 'none',
)
# result 只由 eventType 决定，不允许矛盾组合
ABNORMAL_EVENT_TYPES = (
    'dystocia', 'piglet_danger', 'interval_prolonged', 'labor_prolonged',
    'pipeline_stalled', 'count_jump', 'stage_unknown',
)
LEGAL_STAGES = ('产前', '努责', '产出中', '休息')
# 定时上传记录选事件类型的优先级（pipeline_stalled 不参与选取）
BIRTH_EVENT_PRIORITY = (
    'dystocia', 'piglet_danger', 'interval_prolonged', 'labor_prolonged',
    'stage_unknown', 'count_jump', 'first_piglet', 'new_piglet',
    'farrowing_end', 'stage_shift',
)
MODEL_EVENT_TYPES = ('dystocia', 'piglet_danger')   # 布尔型事件：默认置信度 null
PIPELINE_STALL_S = 60.0
SCHEDULE_EVENT_MIN_S = 60.0
MAX_BIRTH_EVENTS = 5000

# ---------------------------------------------------------------- 实时画面推流
# 流水线抽帧是 5 秒一张，给模型推理用；页面上「看实时摄像头」要的是连续画面，
# 那是另一条通道：后端自己拉一路流，用 ffmpeg 转 MJPEG 直接吐给浏览器。
# 为什么不用 HLS/WebRTC：这台设备只有标准库 + ffmpeg，MJPEG 是唯一零依赖、
# <img> 就能播、内网延迟 1 秒内的方案。
LIVE_FPS = int(os.environ.get('PIG_LIVE_FPS') or 8)
LIVE_WIDTH = int(os.environ.get('PIG_LIVE_WIDTH') or 960)
LIVE_QUALITY = int(os.environ.get('PIG_LIVE_Q') or 6)   # ffmpeg -q:v，越小越清晰也越占带宽
LIVE_IDLE_S = 20.0         # 没人看超过这么久就关掉 ffmpeg，省 CPU 和摄像头会话
LIVE_STALL_S = 15.0        # 有人看却这么久没出一帧，判定推流卡死并重启
LIVE_STALL_RETRY = 5       # 连续重启这么多次还不行就停手，把错误写进状态
LIVE_PROBE_TIMEOUT_S = 8.0

# 摄像机管理页：地址连通性探测（只测 TCP 连通，不拉流）的缓存与超时
CAM_PROBE_TTL_S = 8.0
CAM_PROBE_TIMEOUT_S = 1.2
SOURCE_MAX_LEN = 300

# ---------------------------------------------------------------- 录像回放
# 常驻录制：把视频源原样 copy 成 mp4 分段，落在 <data_dir>/../recordings/。
# 不转码（-c copy）几乎不吃 CPU，内存几十 MB；占的主要是磁盘。
RECORD_ENABLED = (os.environ.get('PIG_RECORD') or '1').strip().lower() not in ('0', 'false', 'off', 'no')
RECORD_SEG_S = max(30, int(os.environ.get('PIG_RECORD_SEG') or 600))   # 每段 10 分钟

# 可在页面上改的判定参数（POST /api/config 下发，落盘到 state.json，立即影响判定）
DEFAULT_CONFIG = {
    'endSilenceMin': int(END_SILENCE_MIN),   # 静默多久判定产程结束
    'gapWarnMin': int(GAP_WARN_MIN),         # 产出间隔超过多久触发难产观察
    'laborMaxMin': 240,                      # 产程持续超过多久判为产程过长（分钟）
    'dedupeS': int(ALERT_DEDUPE_S),          # 同类告警去重窗口（秒）
    'countJumpMax': COUNT_JUMP_MAX,          # 单帧头数跳变容差（越大越宽松）
    'source': '',                            # 实时画面源；空则用流水线上报的 source
    'sourceThermal': '',                     # 热成像（红外）画面源；空则从 source 推导 channel=2
    'prompt': '',                            # AI 判定提示词；空=用流水线内置默认
}
CONFIG_RANGES = {
    'endSilenceMin': (5, 180),
    'gapWarnMin': (5, 180),
    'laborMaxMin': (60, 720),
    'dedupeS': (30, 3600),
    'countJumpMax': (1, 10),
}
# 字符串型配置：不走数值区间，单独校验
CONFIG_STRINGS = ('source', 'sourceThermal')
SOURCE_SCHEMES = ('rtsp://', 'rtsps://', 'http://', 'https://')

IMG_EXT = ('.jpg', '.jpeg', '.png')

# 对客户（操作员）不暴露模型标识：键直接删，字符串里的模型名换成中性说法
_HIDDEN_KEYS = ('model', 'modelPath', 'model_path', 'api_base', 'apiBase')


def scrub_model(o):
    if isinstance(o, dict):
        return {k: scrub_model(v) for k, v in o.items() if k not in _HIDDEN_KEYS}
    if isinstance(o, list):
        return [scrub_model(x) for x in o]
    if isinstance(o, str) and 'qwen' in o.lower():
        return 'AI 视觉分析'
    return o

# ---------------------------------------------------------------- 登录与鉴权
# 单账号，够用且好交代：猪场就一个管理员，不做角色体系。
# 密码只存 sha256(salt + pass)，token 是 HMAC 签名的无状态票据，重启服务不用重新登录。
AUTH_FILE = 'auth.json'
AUTH_TTL_S = int(os.environ.get('PIG_AUTH_TTL') or 72 * 3600)   # 默认 72 小时
DEFAULT_USER = os.environ.get('PIG_USER') or 'admin'
DEFAULT_PASS = (os.environ.get('PIG_PW') or os.environ.get('PIG_PASS') or 'CHANGE_ME_ADMIN_PASSWORD')
# 登录失败限流：同一 IP 连续失败 5 次锁 60 秒，之后每多一次翻倍，封顶 15 分钟
AUTH_FAIL_FREE = 5
AUTH_LOCK_BASE_S = 60
AUTH_LOCK_MAX_S = 900
AUTH_FAIL_RESET_S = 600   # 10 分钟没再失败就把计数清零

# 场地信息不在流水线 payload 里，属于部署配置：用环境变量 PIG_FARM / PIG_BARN / PIG_PEN 指定，
# 未配置时留空，前端显示「—」，不再写死试点名称。摄像头 ID 默认 CAM-01，可用 PIG_CAMERA 覆盖。
def _env_text(name: str, default: str = '') -> str:
    return str(os.environ.get(name) or default).strip()


PILOT = {
    'farm': _env_text('PIG_FARM'),
    'barn': _env_text('PIG_BARN'),
    'pen': _env_text('PIG_PEN'),
    'camera': _env_text('PIG_CAMERA', 'CAM-01') or 'CAM-01',
}


def place_text(*parts: str) -> str:
    """拼接已配置的地点片段；都没配置时返回「—」。"""
    return ' · '.join(p for p in parts if p) or '—'

# 可选摄像头清单：默认只有本机真实转发的一路；可用环境变量 CAMERAS 覆盖（逗号分隔）
def _cameras_default():
    import os as _os
    raw = _os.environ.get('CAMERAS', '')
    names = [x.strip() for x in raw.split(',') if x.strip()] if raw else ['CAM-01']
    return [{'id': n, 'label': ('产房双光摄像机' if n == 'CAM-01' else n),
             'rtsp': (f'rtsp://127.0.0.1:8554/{n.lower()}' if n == 'CAM-01' else '')}
            for n in names]

CAMERAS_DEFAULT = _cameras_default()

# 硬件与推理栈的事实记录，出处 D:/qwen/qwen3vl/DEPLOY_EC5500.md（在 EC5500 上实测）
DEVICE_PROFILE = {
    'board': 'EC5550 边缘盒子（Jetson Orin）',
    'os': 'JetPack 6.0 / CUDA 12.2',
    'memory': '统一内存（具体余量运行时读取）',
    'runtime': '本地推理服务',
    'source': '',
}


def live_device_profile() -> dict:
    """按当前机器实况刷新 DEVICE_PROFILE 中易变的数字。
    静态字段（型号/系统/来源）保留，内存占用和运行时版本实时读。
    """
    d = dict(DEVICE_PROFILE)
    try:
        info = {}
        for line in Path('/proc/meminfo').read_text().splitlines():
            k, _, v = line.partition(':')
            info[k] = int(v.strip().split()[0]) * 1024
        total = info.get('MemTotal', 0)
        avail = info.get('MemAvailable', 0)
        if total:
            d['memory'] = (f"{total / 1024**3:.1f} GiB 统一内存"
                           f"（当前可用 {avail / 1024**3:.1f} GiB）")
    except (OSError, ValueError, IndexError):
        pass
    try:
        d['runtime'] = '本地推理服务'
    except Exception:
        pass
    return d


def training_reason() -> str:
    """训练可行性：实时读磁盘/内存，避免写死的旧数字过期。"""
    try:
        du = shutil.disk_usage('/')
        gb = du.free / 1024**3
    except OSError:
        gb = 0.0
    try:
        info = {}
        for line in Path('/proc/meminfo').read_text().splitlines():
            k, _, v = line.partition(':')
            info[k] = int(v.strip().split()[0]) * 1024
        mem_gb = info.get('MemAvailable', 0) / 1024**3
    except (OSError, ValueError, IndexError):
        mem_gb = 0.0
    return (f"当前空余磁盘 {gb:.1f} GB、空余内存 {mem_gb:.1f} GiB，"
            "2B LoRA 至少要 15 GB 磁盘，本机无法训练")


def now_str() -> str:
    return datetime.now().strftime('%Y-%m-%d %H:%M:%S')


def hm(ts: float) -> str:
    return datetime.fromtimestamp(ts).strftime('%H:%M')


def full(ts: float) -> str:
    return datetime.fromtimestamp(ts).strftime('%Y-%m-%d %H:%M:%S')


def jpeg_size(data: bytes) -> tuple[int, int] | None:
    """从 JPEG 的 SOF 段读宽高，不依赖 PIL。

    设备上跑的是系统自带 python3（没有 Pillow），但「这路流到底是 640×360 还是
    1920×1080」是现场最常问的一句，所以直接解文件头。
    """
    if not data or data[:2] != b'\xff\xd8':
        return None
    i, n = 2, len(data)
    sof = (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF)
    while i + 9 < n:
        if data[i] != 0xFF:
            i += 1
            continue
        marker = data[i + 1]
        if marker in sof:
            h = int.from_bytes(data[i + 5:i + 7], 'big')
            w = int.from_bytes(data[i + 7:i + 9], 'big')
            return (w, h) if w and h else None
        if marker == 0xD8 or 0xD0 <= marker <= 0xD9:
            i += 2
            continue
        seg = int.from_bytes(data[i + 2:i + 4], 'big')
        if seg <= 0:
            break
        i += 2 + seg
    return None


class Store:
    """内存状态 + 落盘。单栏试点场景，一次产程一个会话，不需要数据库。"""

    def __init__(self, data_dir: Path, latest_image: Path | None, frames_dir: Path | None,
                 parity: int = 0, ear_tag: str = '待写入',
                 outputs_dir: Path | None = None, vl_api: str = 'http://127.0.0.1:8000'):
        self.lock = threading.RLock()
        self.data_dir = data_dir
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.state_path = data_dir / 'state.json'
        self.latest_image = latest_image
        self.frames_dir = frames_dir
        self.outputs_dir = outputs_dir
        self.vl_api = (vl_api or '').rstrip('/')
        self.parity = parity
        self.ear_tag = ear_tag

        self.records: list[dict] = []
        self.alerts: list[dict] = []
        self.alert_seq = 9000
        self.rr = 0
        self.started = time.time()
        self.last_seen = 0.0
        self.meta = {'source': '', 'model': '', 'prompt': '', 'api_base': ''}
        self.counters = {'analyzed': 0, 'failed': 0, 'reconnects': 0}
        self.config = dict(DEFAULT_CONFIG)
        self.bindings: dict = {}          # 耳标号 -> 摄像头ID
        self.cameras: list = []           # 摄像头清单（可增删）
        self.sows_extra: list = []        # 手工添加的母猪（非流水线，需人工核填）
        self.birth_events: list[dict] = []   # 产程事件识别记录（/api/birth-events）
        self.birth_event_seq = 0
        self._birth_state = self._blank_birth_state()
        self._dirty = False
        self._last_save = 0.0
        self._pj_cache: dict = {}
        self._pj_at = 0.0
        self._cam_probe: dict = {}        # 摄像头地址探测缓存：rtsp -> (时间, 是否可达, 错误)
        self._fs_at = 0.0
        self._fs_size = -1
        self._fs_val: tuple[int, int] | None = None
        self._load()
        self._start_autosave()

    def _start_autosave(self) -> None:
        """后台每隔几秒把没落盘的改动刷一次，避免进程被 kill 时丢最后几帧。

        告警中心只放分娩相关的事（分娩开始 / 难产 / 仔猪危险），
        设备侧的磁盘、内存这些运维指标走 /api/system，不进告警列表。
        """
        def loop() -> None:
            while True:
                time.sleep(SAVE_MIN_INTERVAL_S)
                try:
                    self.flush()
                except Exception:      # noqa: BLE001  守护线程不能因为写盘失败死掉
                    pass

        threading.Thread(target=loop, name='pigapi-autosave', daemon=True).start()

    # ------------------------------------------------------------ 持久化
    def _load(self) -> None:
        if not self.state_path.exists():
            return
        try:
            raw = json.loads(self.state_path.read_text(encoding='utf-8'))
        except (OSError, json.JSONDecodeError):
            return
        self.records = [r for r in (self._norm_record(x) for x in raw.get('records', [])[-MAX_RECORDS:]) if r]
        # 告警中心只留分娩相关；旧版本写进去的磁盘告警在加载时丢掉
        self.alerts = [a for a in raw.get('alerts', [])
                     if isinstance(a, dict) and a.get('id') and a.get('kind') != 'disk']
        # 历史数据里的来源写着具体模型名，对客户不该出现，加载时统一成中性说法
        for a in self.alerts:
            src = str(a.get('source') or '')
            if 'qwen' in src.lower():
                a['source'] = '视觉分析'
        try:
            self.alert_seq = max(9000, int(raw.get('alert_seq', 9000)))
        except (TypeError, ValueError):
            self.alert_seq = 9000
        if isinstance(raw.get('meta'), dict):
            self.meta.update(raw['meta'])
        if isinstance(raw.get('counters'), dict):
            self.counters.update(raw['counters'])
        if isinstance(raw.get('config'), dict):
            for k, v in raw['config'].items():
                if k == 'prompt':
                    self.config['prompt'] = str(v or '')[:8000]
                    continue
                if k in CONFIG_STRINGS:
                    self.config[k] = str(v or '').strip()[:SOURCE_MAX_LEN]
                    continue
                if k in CONFIG_RANGES:
                    try:
                        self.config[k] = self._clamp(k, v)
                    except (TypeError, ValueError):
                        pass
        if isinstance(raw.get('bindings'), dict):
            self.bindings = {str(k)[:40]: str(v)[:40] for k, v in raw['bindings'].items() if str(k).strip()}
        if isinstance(raw.get('cameras'), list):
            self.cameras = [c for c in raw['cameras'] if isinstance(c, dict) and c.get('id')]
        if isinstance(raw.get('sowsExtra'), list):
            self.sows_extra = [x for x in raw['sowsExtra'] if isinstance(x, dict) and x.get('id')]
        if isinstance(raw.get('birthEvents'), list):
            self.birth_events = [e for e in (self._norm_birth_event(x) for x in raw['birthEvents'][-MAX_BIRTH_EVENTS:]) if e]
        try:
            self.birth_event_seq = max(0, int(raw.get('birthEventSeq', 0)))
        except (TypeError, ValueError):
            self.birth_event_seq = 0
        if self.birth_events:
            self.birth_event_seq = max(self.birth_event_seq, max(e.get('seq', 0) for e in self.birth_events))
        self._restore_birth_state()
        if self.records:
            self.last_seen = self.records[-1].get('ts', 0)

    def _save(self, force: bool = False) -> None:
        """节流落盘：2 秒内的多次写入只留最后一次，由 autosave 线程兜底。"""
        now = time.time()
        if not force and now - self._last_save < SAVE_MIN_INTERVAL_S:
            self._dirty = True
            return
        payload = {
            'records': self.records[-MAX_RECORDS:],
            'alerts': self.alerts[-500:],
            'alert_seq': self.alert_seq,
            'meta': self.meta,
            'counters': self.counters,
            'config': self.config,
            'bindings': self.bindings,
            'cameras': self.cameras,
            'sowsExtra': self.sows_extra,
            'birthEvents': self.birth_events[-MAX_BIRTH_EVENTS:],
            'birthEventSeq': self.birth_event_seq,
        }
        tmp = self.state_path.with_suffix('.tmp')
        try:
            tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding='utf-8')
            tmp.replace(self.state_path)
            self._dirty = False
            self._last_save = now
        except OSError:
            self._dirty = True

    @staticmethod
    def _clamp(key: str, value):
        lo, hi = CONFIG_RANGES[key]
        if key == 'countJumpMax':
            return max(lo, min(hi, int(value)))
        return max(lo, min(hi, int(float(value))))

    def update_config(self, patch: dict) -> dict:
        """只接受白名单内的键，越界值夹到合法区间，非法值直接抛给调用方。"""
        if not isinstance(patch, dict):
            raise ValueError('config 必须是对象')
        applied = {}
        with self.lock:
            for k, v in patch.items():
                if k == 'prompt':
                    txt = str(v or '')
                    if len(txt) > 8000:
                        raise ValueError('提示词不能超过 8000 个字符')
                    self.config['prompt'] = txt
                    applied['prompt'] = txt
                    continue
                if k in CONFIG_STRINGS:
                    s = str(v or '').strip()
                    if len(s) > SOURCE_MAX_LEN:
                        raise ValueError(f'视频源地址不能超过 {SOURCE_MAX_LEN} 个字符')
                    if s and not s.startswith(SOURCE_SCHEMES + ('/',)):
                        raise ValueError('视频源要以 rtsp:// / rtsps:// / http:// / https:// 开头')
                    self.config[k] = s
                    applied[k] = s
                    continue
                if k not in CONFIG_RANGES:
                    continue
                self.config[k] = self._clamp(k, v)
                applied[k] = self.config[k]
            if applied:
                self._save(force=True)
        return applied

    def flush(self) -> None:
        with self.lock:
            if self._dirty:
                self._save(force=True)

    # ------------------------------------------------------------ 写入
    def record_alert(self, kind: str, level: str, atype: str, desc: str, conf=None,
                     frame=None) -> None:
        """同类告警在 ALERT_DEDUPE_S 内只记一条，避免每秒刷屏。

        frame 是触发告警的那一帧序号；留一份图片副本，逾期抽帧目录会把它覆盖掉。
        """
        now = time.time()
        for a in reversed(self.alerts[-50:]):
            if a['kind'] == kind and now - a['ts'] < self.config['dedupeS']:
                return
        self.alert_seq += 1
        aid = f'AL-{self.alert_seq}'
        self.alerts.append({
            'id': aid,
            'kind': kind,
            'ts': now,
            'time': full(now),
            'level': level,
            'type': atype,
            'desc': desc,
            'earTag': self.ear_tag,
            'barn': PILOT['barn'],
            'pen': PILOT['pen'],
            'status': 'pending',
            'handler': '',
            'handleNote': '',
            'conf': conf,
            'frame': (f'{int(frame):06d}' if frame else ''),
            'source': '视觉分析',
        })
        if frame:
            self._cache_alert_image(aid, frame)

    def _cache_alert_image(self, alert_id: str, frame) -> None:
        """把告警那一帧复制到 data/alerts_img/。

        帧图由流水线循环覆盖，不立刻留副本，过一阵就只剩一个空编号。
        推送发生在图片落盘前后，所以要重试几次。
        """
        if not self.frames_dir:
            return
        try:
            name = f'{int(frame):06d}.jpg'
        except (TypeError, ValueError):
            return
        dst = self.data_dir / 'alerts_img' / f'{alert_id}.jpg'

        def work():
            for _ in range(10):
                src = self.frames_dir / name
                if src.is_file():
                    try:
                        dst.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copyfile(src, dst)
                        return
                    except OSError:
                        pass
                time.sleep(2)

        threading.Thread(target=work, daemon=True).start()

    def alert_image_path(self, aid: str):
        """告警配图：优先用留存的副本，没有就按帧号回抽帧目录捞一次。"""
        aid = os.path.basename((aid or '').strip())
        if not aid:
            return None
        cache = self.data_dir / 'alerts_img' / f'{aid}.jpg'
        if cache.is_file():
            return cache
        for a in self.alerts:
            if a.get('id') == aid and a.get('frame') and self.frames_dir:
                p = self.frames_dir / f"{a['frame']}.jpg"
                if p.is_file():
                    try:
                        cache.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copyfile(p, cache)
                        return cache
                    except OSError:
                        return p
        return None

    # ------------------------------------------------ 提示词与录像（v3 新增）
    def prompt_file(self):
        """流水线读取的提示词文件；空文件不存在时用它内置的默认提示词。"""
        if self.outputs_dir:
            return self.outputs_dir / 'live' / 'prompt.txt'
        if self.frames_dir:
            return self.frames_dir.parent / 'prompt.txt'
        return None

    def active_prompt(self) -> str:
        """流水线回报的、当前实际在用的提示词（没配自定义时就是内置默认）。"""
        p = self.prompt_file()
        if not p:
            return ''
        try:
            ap = p.parent / 'active_prompt.txt'
            if ap.is_file():
                return ap.read_text(encoding='utf-8').strip()
        except OSError:
            pass
        return ''

    def set_prompt(self, txt: str) -> None:
        with self.lock:
            self.config['prompt'] = txt
            self._save(force=True)
        p = self.prompt_file()
        if not p:
            return
        try:
            p.parent.mkdir(parents=True, exist_ok=True)
            if txt.strip():
                p.write_text(txt, encoding='utf-8')
            elif p.is_file():
                p.unlink()
        except OSError:
            pass

    def recordings_dir(self):
        return self.data_dir.parent / 'recordings'

    def recordings_payload(self) -> dict:
        d = self.recordings_dir()
        items = []
        if d.is_dir():
            for p in sorted(d.glob('*.mp4'), reverse=True)[:500]:
                try:
                    st = p.stat()
                except OSError:
                    continue
                items.append({
                    'name': p.name,
                    'size': st.st_size,
                    'ts': st.st_mtime,
                    'time': time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(st.st_mtime)),
                })
        rec = _recorder_state(self)
        return {
            'items': items,
            'count': len(items),
            'totalBytes': sum(i['size'] for i in items),
            'exists': d.is_dir(),
            'record': rec,
        }

    def recording_path(self, name: str):
        name = os.path.basename((name or '').strip())
        if not name or not name.lower().endswith('.mp4'):
            return None
        p = self.recordings_dir() / name
        return p if p.is_file() else None

    def _norm_record(self, p: dict) -> dict | None:
        """把一条外来/历史帧整成内部统一结构。

        外部数据、州文件都可能缺字段或类型不对（旧版本 state.json、手工改坏的文件），
        这里一次性兜住，返回 None 表示这条记录没法用、直接丢弃。
        """
        if not isinstance(p, dict):
            return None
        try:
            ts = float(p.get('ts'))
        except (TypeError, ValueError):
            ts = time.time()
        try:
            return {
                'seq': int(p.get('seq') or 0),
                'stage': str(p.get('stage') or '未知'),
                'piglet_count': max(0, int(p.get('piglet_count') or 0)),
                'dystocia': bool(p.get('dystocia')),
                'crushed_piglet': bool(p.get('crushed_piglet')),
                'alert': str(p.get('alert') or ''),
                'text': str(p.get('text') or ''),
                'latency_s': float(p.get('latency_s') or 0),
                'ts': ts,
                'time': p.get('time') or hm(ts),
                'analyzed_at': p.get('analyzed_at') or full(ts),
                'source': p.get('source') or self.meta.get('source', ''),
                'model': p.get('model') or self.meta.get('model', ''),
            }
        except (TypeError, ValueError):
            return None

    def ingest(self, payload: dict) -> int:
        items = payload.get('records') if isinstance(payload.get('records'), list) else [payload]
        added = 0
        birth_dirty = False
        with self.lock:
            for p in items:
                rec = self._norm_record(p)
                if rec is None:
                    continue
                self.records.append(rec)
                added += 1

                for key in ('source', 'model', 'prompt', 'api_base'):
                    if p.get(key):
                        self.meta[key] = p[key]

                # 首胎 / 难产 / 压仔 三类即时告警
                if rec['piglet_count'] > 0 and not any(
                        r['piglet_count'] > 0 for r in self.records[:-1][-200:]):
                    self.record_alert('start', 'info', '分娩开始',
                                      f"第{rec['seq']}帧画面疑似出现首头仔猪，开始计时（模型计数仅供参考）",
                                      frame=rec['seq'])
                if rec['dystocia']:
                    self.record_alert('dystocia', 'urgent', '难产预警',
                                      f"第{rec['seq']}帧画面出现难产相关特征（努姿势/卡位），请人工现场核实",
                                      frame=rec['seq'])
                if rec['crushed_piglet']:
                    self.record_alert('crushed', 'urgent', '仔猪危险',
                                      f"第{rec['seq']}帧疑似压仔风险（仔猪靠近母猪躯干），请人工确认",
                                      frame=rec['seq'])

                # 同步写产程事件识别记录（事件触发 + 每 60 秒定时上传），/api/birth-events 的唯一数据来源
                if self._write_birth_events(rec, p if isinstance(p, dict) else {}):
                    birth_dirty = True

            if len(self.records) > MAX_RECORDS:
                self.records = self.records[-MAX_RECORDS:]
            self.last_seen = time.time()
            self.counters['analyzed'] += added
            # 有新增产程事件时立即落盘，避免马上重启丢记录
            self._save(force=birth_dirty)
        return added

    def handle_alert(self, alert_id: str, handler: str, note: str) -> bool:
        with self.lock:
            for a in self.alerts:
                if a['id'] == alert_id:
                    a['status'] = 'done'
                    a['handler'] = handler or '值班人员'
                    a['handleNote'] = note or '已现场查看并处理'
                    self._save()
                    return True
        return False

    # ------------------------------------------------------------ 产程事件识别记录（/api/birth-events）
    @staticmethod
    def _blank_birth_state() -> dict:
        """产程事件去重所需的最小运行状态（重启时从 state.json 的 birthEvents 恢复）。"""
        return {
            'session_start': None,
            'first_written': False,
            'farrowing_end_birth_ts': None,
            'interval_birth_ts': None,
            'labor_written': False,
            'latest_stage': None,
            'max_clean_count': 0,
            'last_type_ts': {},
            'last_schedule_ts': None,
        }

    def _restore_birth_state(self) -> None:
        """重启后从已落盘的帧记录 + birthEvents 恢复去重状态，避免重复写已写过的事件。"""
        st = self._blank_birth_state()
        recs = self.records
        cut = 0
        for i in range(len(recs) - 1, 0, -1):
            if recs[i]['ts'] - recs[i - 1]['ts'] > SESSION_GAP_S:
                cut = i
                break
        sess = recs[cut:]
        session_start = sess[0]['ts'] if sess else None
        st['session_start'] = session_start
        if sess:
            cleaned = self._clean_counts(sess)
            st['max_clean_count'] = cleaned[-1] if cleaned else 0
            for r in sess:
                if r.get('stage') in LEGAL_STAGES:
                    st['latest_stage'] = r['stage']
        for e in self.birth_events:
            ft = float(e.get('frameTs', e.get('ts')) or 0)
            et = e.get('eventType')
            if e.get('trigger') == 'schedule':
                ts = float(e.get('ts') or 0)
                if st['last_schedule_ts'] is None or ts > st['last_schedule_ts']:
                    st['last_schedule_ts'] = ts
                continue
            prev = st['last_type_ts'].get(et)
            if prev is None or ft > prev:
                st['last_type_ts'][et] = ft
            if session_start is not None and ft < session_start:
                continue
            if et == 'first_piglet':
                st['first_written'] = True
            elif et == 'labor_prolonged':
                st['labor_written'] = True
            elif et == 'farrowing_end':
                b = e.get('birthTs')
                if b is not None:
                    st['farrowing_end_birth_ts'] = float(b)
            elif et == 'interval_prolonged':
                b = e.get('birthTs')
                if b is not None:
                    st['interval_birth_ts'] = float(b)
        self._birth_state = st

    @staticmethod
    def _event_result(event_type: str) -> str:
        return 'abnormal' if event_type in ABNORMAL_EVENT_TYPES else 'normal'

    @staticmethod
    def _default_confidence(event_type: str):
        # 模型布尔型事件默认没有概率，不编造；其余规则确定型默认 1.0
        return None if event_type in MODEL_EVENT_TYPES else 1.0

    def _norm_birth_event(self, p: dict) -> dict | None:
        """把一条已落盘的事件记录整成统一结构；缺 ts 的没法排时间线，直接丢弃。"""
        if not isinstance(p, dict):
            return None
        try:
            ts = float(p.get('ts'))
        except (TypeError, ValueError):
            return None
        trig = p.get('trigger') if p.get('trigger') in BIRTH_EVENT_TRIGGERS else 'event'
        etype = p.get('eventType') if p.get('eventType') in BIRTH_EVENT_TYPES else 'none'
        res = self._event_result(etype)      # result 必须与 eventType 自洽
        conf = p.get('confidence')
        if conf is None or isinstance(conf, bool):
            conf = None
        else:
            try:
                conf = round(max(0.0, min(1.0, float(conf))), 2)
            except (TypeError, ValueError):
                conf = None
        try:
            seq = int(p.get('seq') or 0)
        except (TypeError, ValueError):
            seq = 0
        try:
            frame_ts = float(p.get('frameTs'))
        except (TypeError, ValueError):
            frame_ts = ts
        row = {
            'id': str(p.get('id') or f'BE-{seq:06d}'),
            'seq': seq,
            'ts': ts,
            'frameTs': frame_ts,
            'time': str(p.get('time') or full(ts)),
            'trigger': trig,
            'result': res,
            'eventType': etype,
            'desc': str(p.get('desc') or ''),
            'confidence': conf,
        }
        for k in ('count',):
            if p.get(k) is not None:
                try:
                    row[k] = int(p[k])
                except (TypeError, ValueError):
                    pass
        for k in ('birthTs',):
            if p.get(k) is not None:
                try:
                    row[k] = float(p[k])
                except (TypeError, ValueError):
                    pass
        if isinstance(p.get('toStage'), str) and p['toStage']:
            row['toStage'] = p['toStage']
        return row

    @staticmethod
    def _default_event_desc(event_type: str) -> str:
        return {
            'first_piglet': '检测到第一头仔猪产出，产程开始计时',
            'new_piglet': '检测到新增仔猪产出',
            'farrowing_end': '静默达到阈值，判定产程结束',
            'stage_shift': '产程阶段发生变化',
            'dystocia': '疑似难产特征（努责/卡位），需人工现场核实',
            'piglet_danger': '疑似仔猪危险（压仔），需立即现场核实',
            'interval_prolonged': '产程间歇延长，观察中',
            'labor_prolonged': '产程持续时间达到阈值，产程过长',
            'pipeline_stalled': '分析中断后恢复',
            'count_jump': '头数跳变已丢弃',
            'stage_unknown': '阶段值不在合法阶段枚举内',
            'none': '未识别到产程事件',
        }.get(event_type, '未识别到产程事件')

    @staticmethod
    def _payload_event_fields(p: dict) -> dict:
        """payload 自带的 trigger / result / eventType / confidence，合法才采用（优先于本地推导）。"""
        out: dict = {}
        if not isinstance(p, dict):
            return out
        if p.get('trigger') in BIRTH_EVENT_TRIGGERS:
            out['trigger'] = p['trigger']
        if p.get('result') in BIRTH_EVENT_RESULTS:
            out['result'] = p['result']
        if p.get('eventType') in BIRTH_EVENT_TYPES:
            out['eventType'] = p['eventType']
        conf = p.get('confidence')
        if conf is not None and not isinstance(conf, bool):
            try:
                v = float(conf)
                if math.isfinite(v):
                    out['confidence'] = round(max(0.0, min(1.0, v)), 2)
            except (TypeError, ValueError):
                pass
        return out

    def _push_birth_event(self, rec: dict, trigger: str, event_type: str,
                          desc: str, confidence, *, event_ts: float | None = None,
                          extra: dict | None = None) -> dict:
        """追加一条产程事件识别记录（调用方需持锁，落盘由 ingest 统一保存）。"""
        self.birth_event_seq += 1
        frame_ts = float(rec['ts'])
        ts = frame_ts if event_ts is None else float(event_ts)
        row = {
            'id': f'BE-{self.birth_event_seq:06d}',
            'seq': self.birth_event_seq,
            'ts': ts,
            'frameTs': frame_ts,
            'time': full(ts),
            'trigger': trigger,
            'result': self._event_result(event_type),
            'eventType': event_type,
            'desc': desc,
            'confidence': confidence,
        }
        if extra:
            row.update(extra)
        self.birth_events.append(row)
        if len(self.birth_events) > MAX_BIRTH_EVENTS:
            self.birth_events = self.birth_events[-MAX_BIRTH_EVENTS:]
        return row

    def _session_slice(self) -> list[dict]:
        """当前产程会话的记录（从后往前遇到 > SESSION_GAP_S 的间隔就切段）。调用方需持锁。"""
        recs = self.records
        cut = 0
        for i in range(len(recs) - 1, 0, -1):
            if recs[i]['ts'] - recs[i - 1]['ts'] > SESSION_GAP_S:
                cut = i
                break
        return recs[cut:]

    def _write_birth_events(self, rec: dict, payload: dict) -> bool:
        """每帧同步写产程事件识别记录（调用方需持锁）；事件触发与 60 秒定时上传分开判定。

        返回本次是否新增了记录（用于立即落盘）。
        """
        st = self._birth_state
        cfg = self.config
        dedupe_s = float(cfg['dedupeS'])
        gap_warn_s = float(cfg['gapWarnMin']) * 60.0
        end_silence_s = float(cfg['endSilenceMin']) * 60.0
        labor_max_s = float(cfg.get('laborMaxMin', DEFAULT_CONFIG['laborMaxMin'])) * 60.0
        jump_max = int(cfg['countJumpMax'])

        # ---- 当前产程会话 + 与 derive() 同口径的清洗计数
        sess = self._session_slice()
        session_start = sess[0]['ts'] if sess else rec['ts']
        if st.get('session_start') != session_start:
            # 新产程：重置会话内的一次性状态；跨会话去重/定时窗口保留
            st['session_start'] = session_start
            st['first_written'] = False
            st['farrowing_end_birth_ts'] = None
            st['interval_birth_ts'] = None
            st['labor_written'] = False
            st['latest_stage'] = None
            st['max_clean_count'] = 0

        cleaned = self._clean_counts(sess)
        cur = cleaned[-1] if cleaned else 0
        cur_raw = max(0, int(rec.get('piglet_count') or 0))
        now_ts = float(rec['ts'])
        prev_global = self.records[-2] if len(self.records) >= 2 else None

        first_ts = None
        last_birth_ts = None
        prev_val = 0
        for i, c in enumerate(cleaned):
            if c > 0 and first_ts is None:
                first_ts = sess[i]['ts']
            if c > prev_val:
                last_birth_ts = sess[i]['ts']
            prev_val = c

        # 帧内每个事件独立判定：candidates=准备写入的 event 记录；frame_hits=本帧命中的类型（定时上传选型用）
        candidates: list[dict] = []
        frame_hits: dict[str, str] = {}

        # ---- pipeline_stalled 分析中断（断流）：恢复后的第一帧补写；不参与定时选型
        if prev_global is not None:
            gap_s = now_ts - float(prev_global['ts'])
            if gap_s > PIPELINE_STALL_S:
                last_ts = st['last_type_ts'].get('pipeline_stalled')
                if last_ts is None or now_ts - last_ts >= dedupe_s:
                    desc = (f"与上一帧间隔 {int(round(gap_s))} 秒，分析中断后已恢复"
                            f"（中断期间无帧数据，不补写）")
                    candidates.append({
                        'eventType': 'pipeline_stalled', 'event_ts': now_ts,
                        'desc': desc, 'extra': None,
                    })

        # ---- first_piglet 第一头：与现有「分娩开始」告警同一条件、同一时刻
        first_cond = (rec['piglet_count'] > 0 and not any(
            r['piglet_count'] > 0 for r in self.records[:-1][-200:]))
        if first_cond:
            fdesc = (f"第{rec['seq']}帧检出首头仔猪，画面计数 {rec['piglet_count']} 头，产程开始计时")
            frame_hits['first_piglet'] = fdesc
            if not st['first_written']:
                candidates.append({
                    'eventType': 'first_piglet', 'event_ts': now_ts,
                    'desc': fdesc, 'extra': None,
                })

        # ---- new_piglet 新增产出：清洗后累计最大头数再次增加（首胎那次不算），同一累计头数只写一次
        old_max = int(st['max_clean_count'])
        if cur > old_max:
            # 首次达到 cur 的帧（跳变被下一帧确认时，首次达到的是上一帧）
            j = len(cleaned) - 1
            while j > 0 and cleaned[j - 1] == cur:
                j -= 1
            event_ts = sess[j]['ts']
            prev_add_ts = None
            if j > 0:
                if j == 1 and cleaned[0] > 0:
                    prev_add_ts = sess[0]['ts']
                else:
                    for k in range(j - 1, 0, -1):
                        if cleaned[k] > cleaned[k - 1]:
                            prev_add_ts = sess[k]['ts']
                            break
                    if prev_add_ts is None and cleaned[0] > 0:
                        prev_add_ts = sess[0]['ts']
            interval_min = ((event_ts - prev_add_ts) / 60.0) if prev_add_ts is not None else 0.0
            if old_max > 0:
                ndesc = (f"累计头数达到 {cur} 头，本次新增 {cur - old_max} 头，"
                         f"距上次新增间隔 {interval_min:.1f} 分钟")
                frame_hits['new_piglet'] = ndesc
                candidates.append({
                    'eventType': 'new_piglet', 'event_ts': event_ts,
                    'desc': ndesc, 'extra': {'count': cur},
                })
            st['max_clean_count'] = cur
        elif cur > int(st['max_clean_count']):
            st['max_clean_count'] = cur

        # ---- stage_shift 阶段切换 + stage_unknown 阶段未知
        cur_stage = rec.get('stage')
        if cur_stage in LEGAL_STAGES:
            prev_stage = st['latest_stage']
            if prev_stage is None or cur_stage != prev_stage:
                from_stage = prev_stage if prev_stage else '初始'
                sdesc = f"阶段由「{from_stage}」变为「{cur_stage}」"
                frame_hits['stage_shift'] = sdesc
                candidates.append({
                    'eventType': 'stage_shift', 'event_ts': now_ts,
                    'desc': sdesc, 'extra': {'toStage': cur_stage},
                })
            st['latest_stage'] = cur_stage
        elif cur_stage and str(cur_stage).strip() not in ('未知', '无数据'):
            # 「未知」是模型对“画面里没有母猪/不可判定”的约定输出（见提示词），不是异常；
            # 只有模型吐出真正非法的阶段值（不是产前/努责/产出中/休息/未知）才记 stage_unknown。
            udesc = (f"当前阶段「{cur_stage}」不在合法阶段"
                     f"（产前/努责/产出中/休息）内")
            frame_hits['stage_unknown'] = udesc
            last_ts = st['last_type_ts'].get('stage_unknown')
            if last_ts is None or now_ts - last_ts >= dedupe_s:
                candidates.append({
                    'eventType': 'stage_unknown', 'event_ts': now_ts,
                    'desc': udesc, 'extra': None,
                })

        # ---- farrowing_end 产程结束 / interval_prolonged 间歇延长 / labor_prolonged 产程过长
        silence_s = (now_ts - last_birth_ts) if last_birth_ts is not None else 0.0
        ended_cond = (first_ts is not None and last_birth_ts is not None
                      and silence_s >= end_silence_s)
        if ended_cond:
            end_event_ts = last_birth_ts + end_silence_s
            edesc = (f"最后一次新增后静默 {silence_s / 60.0:.1f} 分钟，达到产程结束阈值 "
                     f"{cfg['endSilenceMin']} 分钟，判定产程结束（累计 {cur} 头）")
            frame_hits['farrowing_end'] = edesc
            already_end = (st['farrowing_end_birth_ts'] is not None and
                           abs(float(st['farrowing_end_birth_ts']) - float(last_birth_ts)) < 1e-6)
            if not already_end:
                candidates.append({
                    'eventType': 'farrowing_end', 'event_ts': end_event_ts,
                    'desc': edesc, 'extra': {'birthTs': last_birth_ts},
                })

        if (first_ts is not None and last_birth_ts is not None
                and gap_warn_s <= silence_s < end_silence_s):
            idesc = (f"距最后一次新增已静默 {silence_s / 60.0:.1f} 分钟，达到间隔阈值 "
                     f"{cfg['gapWarnMin']} 分钟，尚未达到结束阈值，观察中")
            frame_hits['interval_prolonged'] = idesc
            same_period = (st['interval_birth_ts'] is not None and
                           abs(float(st['interval_birth_ts']) - float(last_birth_ts)) < 1e-6)
            last_ts = st['last_type_ts'].get('interval_prolonged')
            dedupe_ok = last_ts is None or now_ts - last_ts >= dedupe_s
            if not same_period and dedupe_ok:
                candidates.append({
                    'eventType': 'interval_prolonged', 'event_ts': now_ts,
                    'desc': idesc, 'extra': {'birthTs': last_birth_ts},
                })

        if first_ts is not None and not ended_cond:
            elapsed_s = now_ts - first_ts
            if elapsed_s >= labor_max_s:
                lmin = int(cfg.get('laborMaxMin', DEFAULT_CONFIG['laborMaxMin']))
                ldesc = (f"产程已持续 {elapsed_s / 60.0:.1f} 分钟，达到产程过长阈值 {lmin} 分钟")
                frame_hits['labor_prolonged'] = ldesc
                if not st['labor_written']:
                    candidates.append({
                        'eventType': 'labor_prolonged', 'event_ts': now_ts,
                        'desc': ldesc, 'extra': None,
                    })

        # ---- count_jump 头数跳变：上一帧被 _clean_counts 判为跳变丢弃，且当前帧回落
        if len(sess) >= 2:
            prev_rec = sess[-2]
            run_max_before = cleaned[-3] if len(cleaned) >= 3 else 0
            prev_raw = max(0, int(prev_rec.get('piglet_count') or 0))
            cand_val = max(run_max_before, prev_raw)
            if cand_val - run_max_before > jump_max and cur_raw < cand_val - 1:
                jdesc = (f"头数由历史最大 {run_max_before} 头跳变到原始 {prev_raw} 头，"
                         f"超过跳变上限 {jump_max}，且下一帧回落至 {cur_raw} 头，已丢弃")
                frame_hits['count_jump'] = jdesc
                last_ts = st['last_type_ts'].get('count_jump')
                if last_ts is None or now_ts - last_ts >= dedupe_s:
                    candidates.append({
                        'eventType': 'count_jump', 'event_ts': prev_rec['ts'],
                        'desc': jdesc, 'extra': None,
                    })

        # ---- dystocia 难产 / piglet_danger 压仔：布尔标记，各自按 dedupeS 独立去重
        if rec['dystocia']:
            ddesc = (f"第{rec['seq']}帧画面出现难产相关特征（努责/卡位），"
                     f"请人工现场核实")
            frame_hits['dystocia'] = ddesc
            last_ts = st['last_type_ts'].get('dystocia')
            if last_ts is None or now_ts - last_ts >= dedupe_s:
                candidates.append({
                    'eventType': 'dystocia', 'event_ts': now_ts,
                    'desc': ddesc, 'extra': None,
                })
        if rec['crushed_piglet']:
            cdesc = (f"第{rec['seq']}帧疑似压仔风险（仔猪靠近母猪躯干），"
                     f"请立即现场核实")
            frame_hits['piglet_danger'] = cdesc
            last_ts = st['last_type_ts'].get('piglet_danger')
            if last_ts is None or now_ts - last_ts >= dedupe_s:
                candidates.append({
                    'eventType': 'piglet_danger', 'event_ts': now_ts,
                    'desc': cdesc, 'extra': None,
                })

        # ---- payload 自带字段（合法才采用，否则回退本地推导）
        explicit = self._payload_event_fields(payload)
        p_trigger = explicit.get('trigger')
        p_etype = explicit.get('eventType')
        p_conf = explicit.get('confidence')
        has_p_conf = 'confidence' in explicit
        wrote = False

        # ---- 写入 event 记录（payload trigger=schedule 时本帧不写 event 记录）
        if p_trigger != 'schedule':
            written_types: set[str] = set()
            total_c = len(candidates)
            for cand in candidates:
                local_etype = cand['eventType']
                final_etype = local_etype
                if p_etype and p_etype != 'none':
                    if total_c == 1 or p_etype == local_etype:
                        final_etype = p_etype
                if final_etype == 'none' or final_etype in written_types:
                    continue
                extra = dict(cand.get('extra') or {})
                if final_etype in ('farrowing_end', 'interval_prolonged') and last_birth_ts is not None:
                    extra['birthTs'] = last_birth_ts
                if final_etype == 'new_piglet':
                    extra.setdefault('count', cur)
                desc = cand['desc'] if final_etype == local_etype else self._default_event_desc(final_etype)
                conf = p_conf if has_p_conf else self._default_confidence(final_etype)
                self._push_birth_event(rec, 'event', final_etype, desc, conf,
                                       event_ts=cand['event_ts'], extra=extra or None)
                wrote = True
                written_types.add(final_etype)
                st['last_type_ts'][final_etype] = now_ts
                if final_etype == 'first_piglet':
                    st['first_written'] = True
                elif final_etype == 'labor_prolonged':
                    st['labor_written'] = True
                elif final_etype == 'farrowing_end':
                    if last_birth_ts is not None:
                        st['farrowing_end_birth_ts'] = last_birth_ts
                elif final_etype == 'interval_prolonged':
                    if last_birth_ts is not None:
                        st['interval_birth_ts'] = last_birth_ts

        # ---- 定时上传记录：每 60 秒最多一条（随帧触发，没有新帧不补写）
        last_sched = st.get('last_schedule_ts')
        due = last_sched is None or (now_ts - float(last_sched) >= SCHEDULE_EVENT_MIN_S)
        if due:
            local_etype = next((t for t in BIRTH_EVENT_PRIORITY if t in frame_hits), 'none')
            if p_etype and p_etype != 'pipeline_stalled':
                s_etype = p_etype
            else:
                s_etype = local_etype
            if s_etype not in BIRTH_EVENT_TYPES:
                s_etype = 'none'
            if s_etype == 'none':
                sdesc = (f"定时上传：未识别到产程事件（当前阶段：{rec.get('stage') or '未知'}，"
                         f"画面计数 {cur} 头）")
            else:
                base_desc = frame_hits.get(s_etype) or self._default_event_desc(s_etype)
                sdesc = '定时上传：' + base_desc
            s_conf = p_conf if has_p_conf else self._default_confidence(s_etype)
            self._push_birth_event(rec, 'schedule', s_etype, sdesc, s_conf)
            st['last_schedule_ts'] = now_ts
            wrote = True

        return wrote

    def birth_events_payload(self, flt: str = 'all') -> dict:
        """/api/birth-events：按 filter 过滤 items；counts 永远按全部记录统计。"""
        flt = str(flt or 'all').strip().lower()
        if flt not in ('all', 'normal', 'abnormal', 'schedule'):
            flt = 'all'
        with self.lock:
            events = sorted(self.birth_events,
                            key=lambda e: (float(e.get('ts', 0)), int(e.get('seq', 0))),
                            reverse=True)
        counts = {
            'all': len(events),
            'normal': sum(1 for e in events if e.get('result') == 'normal'),
            'abnormal': sum(1 for e in events if e.get('result') == 'abnormal'),
            'schedule': sum(1 for e in events if e.get('trigger') == 'schedule'),
        }
        if flt == 'normal':
            rows = [e for e in events if e.get('result') == 'normal']
        elif flt == 'abnormal':
            rows = [e for e in events if e.get('result') == 'abnormal']
        elif flt == 'schedule':
            rows = [e for e in events if e.get('trigger') == 'schedule']
        else:
            rows = events
        sched = [e for e in events if e.get('trigger') == 'schedule']
        if sched:
            last_at = sched[0].get('time') or full(sched[0]['ts'])
            last_ago = max(0, int(time.time() - float(sched[0]['ts'])))
        else:
            last_at, last_ago = '', None
        items = [{
            'id': e.get('id'),
            'time': e.get('time'),
            'trigger': e.get('trigger'),
            'result': e.get('result'),
            'eventType': e.get('eventType'),
            'desc': e.get('desc'),
            'confidence': e.get('confidence'),
        } for e in rows]
        return {'items': items, 'counts': counts,
                'lastUploadAt': last_at, 'lastUploadAgoS': last_ago}

    # ------------------------------------------------------------ 派生：产程全貌
    def _clean_counts(self, sess: list[dict]) -> list[int]:
        """收拾模型的头数抖动/幻觉。

        仔猪只会越生越多，遮挡导致的“变少”不该让计数回退，所以先取单调不减的最大值；
        但如果某一帧突然多出好几头、下一帧又掉回去，那是模型幻觉，不采纳——
        一次幻觉就能把整胎的“已产头数”永久污染成错的。
        """
        raw = [max(0, int(r.get('piglet_count') or 0)) for r in sess]
        clean: list[int] = []
        run_max = 0
        for i, c in enumerate(raw):
            cand = max(run_max, c)
            if cand - run_max > self.config['countJumpMax']:
                nxt = raw[i + 1] if i + 1 < len(raw) else None
                # 大跳变必须下一帧也撑得住才算真出生，否则当误检丢掉
                if nxt is None or nxt < cand - 1:
                    cand = run_max
            run_max = cand
            clean.append(cand)
        return clean

    def derive(self) -> dict:
        with self.lock:
            recs = list(self.records)
        if not recs:
            return self._empty()

        # 只保留最后一次产程：从后往前，遇到大间隔就切段
        cut = 0
        for i in range(len(recs) - 1, 0, -1):
            if recs[i]['ts'] - recs[i - 1]['ts'] > SESSION_GAP_S:
                cut = i
                break
        sess = recs[cut:]
        counts = self._clean_counts(sess)

        first_ts = None
        max_count = 0
        births: list[float] = []      # 每次“新增头数”的时间点
        dystocia_hits: list[dict] = []
        crushed_hits: list[dict] = []
        end_ts = None

        for i, r in enumerate(sess):
            c = counts[i]
            if c > max_count:
                max_count = c
                births.append(r['ts'])
                if first_ts is None:
                    first_ts = r['ts']
            if r['dystocia']:
                dystocia_hits.append(r)
            if r['crushed_piglet']:
                crushed_hits.append(r)

        last_ts = sess[-1]['ts']
        last_birth_ts = births[-1] if births else last_ts

        # 断流保护：管线停掉后时间不能无限往后推，否则一停一夜会被误判成“已生产完”，
        # 但也不能冻死在最后一帧，所以最多再推进 1 分钟。
        now_ts = time.time()
        pipe_gap_s = max(0.0, now_ts - last_ts)
        stalled = pipe_gap_s > 60
        eff_now = last_ts + min(60.0, pipe_gap_s)
        silence_min = (eff_now - last_birth_ts) / 60.0 if births else 0.0

        end_silence = self.config['endSilenceMin']
        ended = bool(births) and silence_min >= end_silence
        if ended:
            end_ts = last_birth_ts + end_silence * 60
            duration_min = (end_ts - first_ts) / 60.0
        else:
            duration_min = (eff_now - first_ts) / 60.0 if first_ts else 0.0

        intervals = []
        for i in range(1, len(births)):
            intervals.append(round((births[i] - births[i - 1]) / 60.0, 1))
        last_gap = intervals[-1] if intervals else 0.0

        return {
            'has_data': True,
            'updated_at': full(self.last_seen or last_ts),
            'stale_s': round(now_ts - (self.last_seen or last_ts), 1),
            'stalled': stalled,
            'stalled_min': round(pipe_gap_s / 60.0, 1),
            'frames': len(sess),
            'first_piglet_ts': first_ts,
            'first_piglet_at': hm(first_ts) if first_ts else '—',
            'first_piglet_full': full(first_ts) if first_ts else '—',
            'last_birth_ts': last_birth_ts if births else None,
            'born': max_count,
            'birth_count_events': len(births),
            'births': [hm(t) for t in births],
            'intervals': intervals,
            'last_gap_min': round(last_gap, 1),
            'silence_min': round(silence_min, 1),
            'ended': ended,
            'end_ts': end_ts,
            'end_at': full(end_ts) if end_ts else '进行中',
            'end_hm': hm(end_ts) if end_ts else '进行中',
            'duration_min': int(round(duration_min)),
            'dystocia': bool(dystocia_hits),
            'dystocia_frames': len(dystocia_hits),
            'dystocia_last': full(dystocia_hits[-1]['ts']) if dystocia_hits else '',
            'piglet_risk': bool(crushed_hits),
            'crushed_frames': len(crushed_hits),
            'crushed_last': full(crushed_hits[-1]['ts']) if crushed_hits else '',
            'stage': sess[-1]['stage'],
            'count_now': sess[-1]['piglet_count'],
            'latency_s': round(sum(r['latency_s'] for r in sess[-20:]) / max(1, len(sess[-20:])), 2),
            'model': '视觉识别模型',
            'source': self.meta.get('source') or (sess[-1].get('source') or ''),
            'parity': self.parity,
        }

    def _empty(self) -> dict:
        return {
            'has_data': False, 'updated_at': '—', 'stale_s': 0, 'stalled': False,
            'stalled_min': 0, 'frames': 0,
            'first_piglet_ts': None, 'first_piglet_at': '—', 'first_piglet_full': '—',
            'last_birth_ts': None,
            'born': 0, 'birth_count_events': 0, 'births': [], 'intervals': [],
            'last_gap_min': 0, 'silence_min': 0, 'ended': False,
            'end_ts': None, 'end_at': '进行中', 'end_hm': '进行中', 'duration_min': 0,
            'dystocia': False, 'dystocia_frames': 0, 'dystocia_last': '',
            'piglet_risk': False, 'crushed_frames': 0, 'crushed_last': '',
            'stage': '待机', 'count_now': 0, 'latency_s': 0,
            'model': '视觉识别模型', 'source': '', 'parity': self.parity,
        }

    # ------------------------------------------------------------ 派生：看板
    def dashboard(self) -> dict:
        d = self.derive()
        with self.lock:
            alerts = [dict(a) for a in self.alerts]
        live = d['stale_s'] < 60

        pending = [a for a in alerts if a['status'] != 'done']
        urgent = [a for a in pending if a['level'] == 'urgent']
        handled = [a for a in alerts if a['status'] == 'done']

        if d['ended']:
            q2_value, q2_unit = d['end_hm'], f"产程 {d['duration_min']} 分钟"
            q2_tone = 'blue'
        elif d['has_data'] and d['first_piglet_ts']:
            q2_value, q2_unit = '计时中', f"已 {d['duration_min']} 分钟"
            q2_tone = 'amber'
        else:
            q2_value, q2_unit = '待产', '未检测到第一头'
            q2_tone = 'amber'

        if d['dystocia']:
            q3_value, q3_tone = '难产预警', 'red'
            q3_unit = f"{d['dystocia_frames']} 帧命中"
        elif d['last_gap_min'] >= self.config['gapWarnMin']:
            q3_value, q3_tone = '观察中', 'amber'
            q3_unit = f"间隔 {d['last_gap_min']} 分钟"
        elif d['has_data']:
            q3_value, q3_tone = '正常', 'blue'
            q3_unit = f"最长间隔 {max(d['intervals']) if d['intervals'] else 0} 分钟"
        else:
            q3_value, q3_tone, q3_unit = '待判定', 'amber', '—'

        if d['piglet_risk']:
            q4_value, q4_tone, q4_unit = f"{d['crushed_frames']} 帧", 'red', '压仔告警'
        elif d['has_data']:
            q4_value, q4_tone, q4_unit = '正常', 'blue', '未见压覆'
        else:
            q4_value, q4_tone, q4_unit = '—', 'blue', '—'

        return {
            'mode': 'live' if d['has_data'] else 'idle',
            'online': live,
            'pilot': {
                'farm': PILOT['farm'],
                'pen': PILOT['pen'],
                'camera': 'CAM-01',
                'mode': '单栏试点',
                'earTag': self.ear_tag,
                'parity': d['parity'],
                'startAt': d['first_piglet_full'] if d['first_piglet_ts'] else '—',
                'updatedAt': d['updated_at'],
                # stalled：管线断流超过 60s，页面要明确提示“数据中断”而不是装作还在算
                'stalled': d['stalled'],
                'stalledMin': d['stalled_min'],
                'dataOnline': live,
            },
            'statCards': [
                {'key': 'sow', 'label': '监测母猪', 'value': 1, 'unit': '头',
                 'delta': '单栏试点', 'trend': 'up', 'icon': 'Files', 'tone': 'blue',
                 'hint': place_text(PILOT['barn'], PILOT['pen'])},
                {'key': 'born', 'label': '已产仔猪', 'value': d['born'], 'unit': '头',
                 'delta': f"检出 {d['birth_count_events']} 次产出", 'trend': 'up',
                 'icon': 'Files', 'tone': 'green', 'hint': f"当前帧判读 {d['count_now']} 头"},
                {'key': 'duration', 'label': '产程时长', 'value': str(d['duration_min']), 'unit': '分钟',
                 'delta': '已结束' if d['ended'] else '仍在进行', 'trend': 'down',
                 'icon': 'Timer', 'tone': 'amber',
                 'hint': f"{d['first_piglet_at']} 开始计时" if d['first_piglet_ts'] else '等待第一头'},
                {'key': 'alerts', 'label': '待处理告警', 'value': len(pending), 'unit': '条',
                 'delta': f"{len(urgent)} 条紧急", 'trend': 'down', 'icon': 'BellFilled',
                 'tone': 'red', 'hint': f"已处理 {len(handled)} 条"},
            ],
            'birthIntervals': {
                'labels': [f'第{i + 1}头' for i in range(len(d['intervals']) + 1)],
                'values': [0] + d['intervals'],
            },
            'fourAnswers': [
                {'key': 'q1', 'q': '① 第一头什么时候产出',
                 'value': d['first_piglet_at'], 'unit': '今日' if d['first_piglet_ts'] else '未开始',
                 'tone': 'blue',
                 'note': '依据模型逐帧输出的阶段判定，抽帧间隔以流水线配置为准'},
                {'key': 'q2', 'q': '② 什么时候生完',
                 'value': q2_value, 'unit': q2_unit, 'tone': q2_tone,
                 'note': f"连续 {self.config['endSilenceMin']} 分钟无新增仔猪即判定结束，当前静默 {d['silence_min']} 分钟"},
                {'key': 'q3', 'q': '③ 会不会难产',
                 'value': q3_value, 'unit': q3_unit, 'tone': q3_tone,
                 'note': f"阈值 {self.config['gapWarnMin']} 分钟；结合模型逐帧的难产标记判断"},
                {'key': 'q4', 'q': '④ 仔猪是否危险',
                 'value': q4_value, 'unit': q4_unit, 'tone': q4_tone,
                 'note': '依据模型逐帧的压仔标记，命中即推飞书；单帧判断仅供人工核实'},
            ],
            'alerts': alerts[-30:],
            'timeline': self._timeline(d, alerts),
            'pipeline': [
                {'key': 'cam', 'name': '产房双光摄像机',
                 'desc': (f"数据中断 {d['stalled_min']} 分钟" if d['stalled']
                          else f"RTSP 抽帧 · 已分析 {d['frames']} 帧"),
                 'state': 'bad' if d['stalled'] else ('ok' if d['has_data'] else 'idle')},
                {'key': 'relay', 'name': 'AI 推理服务',
                 'desc': (f"最后一帧 {d['updated_at']}" if d['stalled']
                          else f"视觉识别 · 单帧 {d['latency_s']}s"),
                 'state': 'bad' if d['stalled'] else ('ok' if live else 'idle')},
                {'key': 'ai', 'name': '事件判定',
                 'desc': f"产程 {d['duration_min']} 分钟 · 告警 {len(pending)} 条待处理",
                 'state': 'bad' if d['stalled'] else ('ok' if live else 'idle')},
            ],
        }

    def _timeline(self, d: dict, alerts: list[dict]) -> list[dict]:
        rows: list[tuple[float, dict]] = []
        if d['first_piglet_ts']:
            rows.append((d['first_piglet_ts'], {
                'time': d['first_piglet_at'], 'type': 'start',
                'text': f"第一头仔猪产出，产程开始计时（共检出 {d['birth_count_events']} 次产出）"}))
        for a in alerts:
            tone = {'urgent': 'danger', 'warn': 'warn', 'info': 'info'}.get(a['level'], 'info')
            if a['kind'] == 'start':
                continue
            text = a['desc']
            if a['status'] == 'done':
                text += f"（{a['handler']} 已处理）"
            rows.append((a['ts'], {'time': hm(a['ts']), 'type': tone, 'text': text}))
        if d['ended'] and d.get('end_ts'):
            # 用真实的结束时刻排序，不能用 time.time()，否则已结束的产程里
            # “产程结束”会永远排在最后一条，时间线顺序会错
            rows.append((d['end_ts'], {'time': d['end_hm'], 'type': 'ok',
                                       'text': f"连续 {self.config['endSilenceMin']} 分钟无新增产出，判定产程结束"}))
        rows.sort(key=lambda x: x[0])
        return [r[1] for r in rows[-8:]]

    # ------------------------------------------------------------ 派生：分娩事件
    def farrowing(self) -> dict:
        dash = self.dashboard()
        d = self.derive()
        answers = {a['key']: a for a in dash['fourAnswers']}

        kpi = [
            {'key': 'start', 'q': '① 什么时候生第一胎？',
             'answer': f"检测到 {d['first_piglet_at']} 产出第一头" if d['first_piglet_ts'] else '等待第一头产出',
             'detail': '依据模型逐帧输出的阶段判定，抽帧间隔以流水线配置为准',
             'accent': 'red', 'value': d['first_piglet_at'],
             'sub': ' · '.join(p for p in (
                 (f"第 {d['parity']} 胎" if d['parity'] else ''),
                 (place_text(PILOT['barn'], PILOT['pen']) if (PILOT['barn'] or PILOT['pen']) else ''),
             ) if p) or '—'},
            {'key': 'end', 'q': '② 什么时候生完？',
             'answer': (f"{d['end_hm']} 判定产程结束" if d['ended']
                        else f"连续 {self.config['endSilenceMin']} 分钟无新产出即判定结束"),
             'detail': f"当前已产 {d['born']} 头，已静默 {d['silence_min']} 分钟",
             'accent': 'green',
             'value': d['end_hm'] if d['ended'] else '计时中',
             'sub': f"产程 {d['duration_min']} 分钟"},
            {'key': 'dystocia', 'q': '③ 中间会不会难产？',
             'answer': ('模型逐帧判定出现过难产特征' if d['dystocia']
                        else ('产程间歇延长，已提级观察' if d['last_gap_min'] >= self.config['gapWarnMin']
                              else '未检出难产特征')),
             'detail': '判定依据：模型逐帧难产标记 + 产程间隔阈值',
             'accent': 'amber',
             'value': '难产预警' if d['dystocia'] else ('观察中' if d['last_gap_min'] >= self.config['gapWarnMin'] else '正常'),
             'sub': f"最长间隔 {max(d['intervals']) if d['intervals'] else 0} 分钟 / 阈值 {self.config['gapWarnMin']}"},
            {'key': 'piglet', 'q': '④ 小猪是否有危险？',
             'answer': (f"{d['crushed_frames']} 帧检出压仔风险，已推送飞书" if d['piglet_risk']
                        else '未检出压覆/窒息特征'),
             'detail': '判定依据：模型逐帧压仔标记（单帧判断，需人工核实）',
             'accent': 'blue',
             'value': f"{d['crushed_frames']} 帧" if d['piglet_risk'] else '正常',
             'sub': '压仔告警' if d['piglet_risk'] else '未见异常'},
        ]

        events = []
        if d['has_data']:
            events.append({
                'id': 'FE-' + datetime.fromtimestamp(d['first_piglet_ts']).strftime('%Y%m%d%H%M')
                if d['first_piglet_ts'] else 'FE-000000000000',
                'earTag': self.ear_tag, 'barn': PILOT['barn'], 'pen': PILOT['pen'],
                'startAt': d['first_piglet_full'],
                'endAt': d['ended'] and d['end_at'] or '进行中',
                'duration': f"{d['duration_min']} 分钟",
                'born': d['born'], 'alive': None, 'weak': None, 'stillborn': None,
                'dystocia': d['dystocia'], 'pigletRisk': d['piglet_risk'],
                # 不伪造置信度：Qwen3-VL 只输出阶段/头数/两个布尔，没有可用的概率值
                'conf': None,
                'status': '已结束' if d['ended'] else '进行中',
            })
        return {'kpi': kpi, 'events': events, 'answers': list(answers.values()), 'raw': d}

    # ------------------------------------------------------------ 派生：告警
    def alerts_payload(self) -> dict:
        with self.lock:
            alerts = [dict(a) for a in self.alerts][::-1]
        return {
            'alerts': alerts,
            'counts': {
                'pending': sum(1 for a in alerts if a['status'] == 'pending'),
                'doing': sum(1 for a in alerts if a['status'] == 'doing'),
                'done': sum(1 for a in alerts if a['status'] == 'done'),
                'all': len(alerts),
            },
        }

    # ------------------------------------------------------------ 摄像机真实状态
    def _camera_active_source(self) -> str:
        """实时画面当前用的源：参数设置里的 source 优先，否则流水线上报的 source。"""
        cfg = str(self.config.get('source') or '').strip()
        if cfg:
            return cfg
        return str(self._pipeline_status().get('source') or '').strip()

    def camera_source(self, cam_id: str = '') -> str:
        """按摄像头编号取 RTSP 地址。

        - 空 / 默认摄像头（PILOT['camera']）：优先用「参数设置」里的实时画面源，
          其次流水线上报的 source（与原来单路逻辑一致）；
        - 其它摄像头：取登记表 cameras 里自己的 rtsp 地址；
          编号不存在或未配置地址返回空串，由调用方给出 503 / 提示。
        """
        cid = str(cam_id or '').strip()
        if not cid or cid == PILOT['camera']:
            return self._camera_active_source()
        cams = self.cameras if self.cameras else CAMERAS_DEFAULT
        for c in cams:
            if str(c.get('id') or '') == cid:
                return str(c.get('rtsp') or '').strip()
        return ''

    def alert_link_state(self, ear_tag: str) -> dict:
        """按耳标汇总告警处理情况，供母猪档案的「状态 / 风险」联动。

        规则：
        - 每类异常告警（难产预警 / 仔猪危险）只看该耳标最近一条；
          最近一条还没处理（pending/doing）→ 对应风险仍在；
          最近一条已处理（done）→ 该风险解除；之后流水线再命中并生成新告警会重新亮起。
        - 没有任何该类告警记录时，退回流水线原始标记，避免旧数据/清空告警后风险凭空消失。
        """
        with self.lock:
            mine = [dict(a) for a in self.alerts
                    if str(a.get('earTag') or '') == str(ear_tag or '')]
        latest: dict[str, dict] = {}
        for a in mine:
            k = str(a.get('kind') or '')
            prev = latest.get(k)
            if prev is None or float(a.get('ts') or 0) >= float(prev.get('ts') or 0):
                latest[k] = a
        handled_abnormal = any(
            k in ('dystocia', 'crushed') and latest.get(k, {}).get('status') == 'done'
            for k in ('dystocia', 'crushed')
        )
        return {
            'latest': latest,
            'handledAbnormal': handled_abnormal,
            'total': len(mine),
            'pending': sum(1 for a in mine if a.get('status') != 'done'),
            'done': sum(1 for a in mine if a.get('status') == 'done'),
        }

    def _probe_camera(self, rtsp: str, fresh: bool = False) -> tuple[bool, str]:
        """探测摄像头是否可达（TCP 连通），结果缓存 CAM_PROBE_TTL_S 秒。

        只测网络连通、不拉流：既不占摄像头并发会话，也不用等首帧。
        摄像头真在出帧时，cameras_payload 会另外按出帧情况判在线。
        """
        now = time.time()
        hit = self._cam_probe.get(rtsp)
        if not fresh and hit and now - hit[0] < CAM_PROBE_TTL_S:
            return bool(hit[1]), str(hit[2])
        ep = _src_host_port(rtsp)
        if ep is None:
            # 本地文件等非网络源：文件在就算可用
            ok = bool(rtsp) and os.path.isfile(rtsp)
            err = '' if ok else '地址无法解析（要以 rtsp:// 或 http:// 开头）'
        else:
            host, port = ep
            try:
                with socket.create_connection((host, port), timeout=CAM_PROBE_TIMEOUT_S):
                    ok, err = True, ''
            except OSError as e:
                ok = False
                err = (getattr(e, 'strerror', '') or str(e) or '连接失败')[:120]
        self._cam_probe[rtsp] = (now, ok, err)
        return ok, err

    def cameras_payload(self, fresh: bool = False) -> dict:
        """摄像机清单 + 每台的真实状态（在线 / 离线 / 未配置地址）。

        默认摄像头的地址取「参数设置」的实时画面源（库里旧的占位转发地址不再展示）。
        在线 = 正在出帧，或后端刚探测到地址可连通；与流水线有没有推帧无关。
        """
        cams = self.cameras if self.cameras else CAMERAS_DEFAULT
        default_id = PILOT['camera']
        active = self._camera_active_source()
        st = STREAM.status()
        streaming = bool(st.get('frame_ok'))
        stream_src = str(st.get('source') or '').strip()

        rows = []
        for c in cams:
            cid = str(c.get('id') or '')
            stored = str(c.get('rtsp') or '').strip()
            rtsp = active if (cid == default_id and active) else stored
            rows.append((cid, c.get('label') or cid, rtsp))

        # 多台一起并行探测，避免一台不可达就把接口拖慢好几秒
        threads = []
        for _, _, rtsp in rows:
            if rtsp:
                t = threading.Thread(target=self._probe_camera, args=(rtsp, fresh), daemon=True)
                t.start()
                threads.append(t)
        for t in threads:
            t.join(timeout=CAM_PROBE_TIMEOUT_S + 1.0)

        items = []
        for cid, label, rtsp in rows:
            this_streaming = bool(rtsp and streaming and stream_src and stream_src == rtsp)
            if not rtsp:
                online, state, err = False, 'unconfigured', '未配置 RTSP 地址'
            else:
                reachable, perr = self._probe_camera(rtsp)
                online = bool(reachable or this_streaming)
                state = 'online' if online else 'offline'
                err = '' if online else (perr or '地址不可达')
            items.append({
                'id': cid,
                'label': label,
                'rtsp': rtsp,
                'rtspMasked': _mask_src(rtsp),
                'online': online,
                'state': state,
                'streaming': this_streaming,
                'error': err,
            })
        return {
            'cameras': items,
            'defaultCamera': default_id,
            'onlineCount': sum(1 for x in items if x['online']),
            'configuredCount': sum(1 for x in items if x['rtsp']),
            'stream': {
                'streaming': streaming,
                'running': bool(st.get('running')),
                'viewers': st.get('viewers', 0),
                'error': st.get('error', ''),
                'source': _mask_src(stream_src),
            },
            'probeTtlSec': CAM_PROBE_TTL_S,
        }

    def live_status(self, cam_id: str = '') -> dict:
        d = self.derive()
        pj = self._pipeline_status()
        fs = self.frame_size()
        st = STREAM.status()
        pj_age = self._pipeline_age_s()
        cid = str(cam_id or '').strip()
        # 流水线自己写的 status.json 超过 90 秒没更新，就认为它已经停了：
        # 里面的 every_sec / thermal / prompt 全是上一轮的死数据，不能继续当真。
        pj_fresh = bool(pj_age is not None and pj_age < 90)
        # 画面在线看的是「真的出帧了」，跟分析数据到没到没有关系。
        camera_online = bool(st['frame_ok'])
        if cid:
            shown_source = self.camera_source(cid)
        else:
            # 推来的记录里没有 source（流水线 payload 不带），退回到流水线自己的 status.json；
            # 页面里单独配了画面源就以它为准——页面上显示的画面必须和地址对得上
            shown_source = (str(self.config.get('source') or '').strip()
                            or d['source'] or pj.get('source') or '')
        return {
            'online': d['stale_s'] < 60,
            'cameraId': cid or PILOT['camera'],
            # 画面链路（本机 ffmpeg 从摄像机拉流）与分析链路（流水线推记录）分开报，
            # 否则一停流水线，页面就误报「摄像头未开启」，其实视频好好的。
            'camera': {
                'online': camera_online,
                'running': st['running'],
                'viewers': st['viewers'],
                'age_s': st['last_frame_age_s'],
                'frames': st['frames'],
                'error': st['error'],
                'source': st['source'],
                'playing_source': st['source'],
            },
            'pipeline': {
                'fresh': pj_fresh,
                'age_s': round(pj_age, 1) if pj_age is not None else None,
            },
            'started_at': full(self.started),
            'uptime_s': int(time.time() - self.started),
            'last_seen': full(self.last_seen) if self.last_seen else None,
            'stale_s': d['stale_s'],
            'analyzed': self.counters.get('analyzed', 0),
            'failed': self.counters.get('failed', 0),
            'model': '视觉识别模型',
            'source': shown_source,
            'latency_s': pj.get('avg_latency_s') or d['latency_s'],
            'stage': d['stage'],
            'piglet_count': d['count_now'],
            'frames': d['frames'],
            # 最新一帧的真实像素尺寸（解 JPEG 头，不依赖 Pillow）
            'frameW': fs[0] if fs else None,
            'frameH': fs[1] if fs else None,
            # 以下来自流水线 status.json，没有就是 None，前端显示「未接入」而不是编一个数
            'every_sec': pj.get('every_sec') if pj_fresh else None,
            'prompt': (pj.get('prompt') or '') if pj_fresh else '',
            'pipeline_uptime_s': pj.get('uptime_s') if pj_fresh else None,
            'pipeline_total': pj.get('analyzed') if pj_fresh else None,
            'pipeline_failed': pj.get('failed') if pj_fresh else None,
            'minio': (pj.get('minio') or None) if pj_fresh else None,
            # 热成像副路的实时指标：热区占比、可分辨热团数、是否检出活体。
            # 流水线本地算（不花模型时间），页面据此显示「活体几团」和夜间兜底状态。
            'thermal': (pj.get('thermal') or None) if pj_fresh else None,
            'thermal_source': (pj.get('thermal_source') or '') if pj_fresh else '',
            'night': pj.get('night') if pj_fresh else None,
            'thermal_age_s': (((pj.get('stream_ir') or {}).get('age_s')) if pj_fresh else None),
        }

    def _pipeline_age_s(self) -> float | None:
        """status.json 的年龄（秒）；文件不在就是 None。"""
        p = None
        if self.frames_dir:
            p = self.frames_dir.parent / 'status.json'
        elif self.outputs_dir:
            p = self.outputs_dir / 'live' / 'status.json'
        if not p or not p.is_file():
            return None
        try:
            return max(0.0, time.time() - p.stat().st_mtime)
        except OSError:
            return None

    # ------------------------------------------------------------ 设备侧状态
    def _pipeline_status(self) -> dict:
        """读流水线自己写的 outputs/live/status.json，3 秒缓存。

        后台原来只能从「推来的记录」推断视频源，排查时看不出流水线当前连的是
        哪路 RTSP、抽帧间隔多少、MinIO 有没有传上去。直接读这份状态最省事。
        """
        now = time.time()
        if now - self._pj_at < 3.0:
            return self._pj_cache
        p = None
        if self.frames_dir:
            p = self.frames_dir.parent / 'status.json'
        elif self.outputs_dir:
            p = self.outputs_dir / 'live' / 'status.json'
        data: dict = {}
        if p and p.is_file():
            try:
                got = json.loads(p.read_text(encoding='utf-8'))
                if isinstance(got, dict):
                    data = got
            except (OSError, ValueError):
                data = {}
        self._pj_cache, self._pj_at = data, now
        return data

    def system_info(self) -> dict:
        """边缘盒子自身状况：磁盘 / 内存 / 负载 / 温度。

        现场最先出问题的往往不是模型，而是磁盘被抽帧写满、内存被推理吃光。
        这两项必须能在后台直接看到，而不是 ssh 上去敲 df。
        """
        disk_total = disk_free = 0
        try:
            du = shutil.disk_usage('/')
            disk_total, disk_free = du.total, du.free
        except OSError:
            pass

        mem_total = mem_avail = 0
        try:
            info = {}
            for line in Path('/proc/meminfo').read_text().splitlines():
                k, _, v = line.partition(':')
                info[k] = int(v.strip().split()[0]) * 1024
            mem_total = info.get('MemTotal', 0)
            mem_avail = info.get('MemAvailable', 0)
        except (OSError, ValueError, IndexError):
            pass

        try:
            load = [round(x, 2) for x in os.getloadavg()]
        except (AttributeError, OSError):
            load = [0.0, 0.0, 0.0]

        uptime_s = 0.0
        try:
            uptime_s = float(Path('/proc/uptime').read_text().split()[0])
        except (OSError, ValueError, IndexError):
            pass

        temp_c = None
        try:
            for zone in sorted(Path('/sys/class/thermal').glob('thermal_zone*')):
                try:
                    t = int((zone / 'temp').read_text().strip()) / 1000.0
                except (OSError, ValueError):
                    continue
                if 0 < t < 150:
                    temp_c = max(temp_c or 0.0, round(t, 1))
        except OSError:
            pass

        return {
            'host': socket.gethostname(),
            'disk': {'total': disk_total, 'free': disk_free,
                     'usedPct': round((disk_total - disk_free) * 100 / disk_total, 1) if disk_total else None},
            'mem': {'total': mem_total, 'available': mem_avail,
                    'usedPct': round((mem_total - mem_avail) * 100 / mem_total, 1) if mem_total else None},
            'load': load,
            'cores': os.cpu_count() or 0,
            'uptimeS': int(uptime_s),
            'tempC': temp_c,
            'time': now_str(),
        }

    def frames(self, limit: int = 200) -> list[dict]:
        if not self.frames_dir or not self.frames_dir.is_dir():
            return []
        files = sorted(
            (p for p in self.frames_dir.iterdir()
             if p.suffix.lower() in ('.jpg', '.jpeg', '.png')),
            key=lambda p: p.name)
        out = []
        for p in files[-limit:]:
            try:
                st = p.stat()
            except OSError:
                continue
            out.append({'name': p.name, 'size': st.st_size,
                        'mtime': full(st.st_mtime), 'url': f'/api/frames/{p.name}'})
        return out

    def frame_bytes(self, name: str) -> tuple[bytes, str] | None:
        if not self.frames_dir or not self.frames_dir.is_dir():
            return None
        if '/' in name or '\\' in name or name.startswith('.'):
            return None
        p = self.frames_dir / name
        if not p.is_file():
            return None
        ctype = mimetypes.guess_type(p.name)[0] or 'application/octet-stream'
        return p.read_bytes(), ctype

    def latest_bytes(self) -> bytes | None:
        for cand in [self.latest_image] if self.latest_image else []:
            try:
                if cand and cand.is_file():
                    return cand.read_bytes()
            except OSError:
                pass
        return None

    def frame_size(self) -> tuple[int, int] | None:
        """最新帧的像素尺寸，按文件 mtime 缓存，避免每次轮询都重读 40KB。"""
        p = self.latest_image
        if not p:
            return None
        try:
            st = p.stat()
        except OSError:
            return None
        if self._fs_at == st.st_mtime and self._fs_size == st.st_size:
            return self._fs_val
        data = None
        try:
            with p.open('rb') as f:
                data = f.read(65536)
        except OSError:
            return None
        val = jpeg_size(data)
        self._fs_at, self._fs_size, self._fs_val = st.st_mtime, st.st_size, val
        return val

    # ------------------------------------------------------------ 派生：档案 / 数据集 / 模型
    def sows_payload(self) -> dict:
        """单栏试点只有一头在监母猪，档案不手填，全部由流水线逐帧结果聚合。"""
        d = self.derive()
        live = d['stale_s'] < 60
        # 实时画面里确实拍到母猪才算有依据：模型只在画面是产床上的母猪时给出
        # 产前/努责/产出中/休息，拍不到猪（或断流没当前画面）一律回「未知」。
        # 此时状态与风险都必须是「无数据」，不能拿历史记录硬套成「待产 / 正常」。
        stage_now = str(d.get('stage') or '').strip()
        sees_sow = (d['has_data'] and live and not d['stalled']
                    and stage_now not in ('', '未知', '无数据'))
        # 告警处理状态参与「状态 / 风险」判定：异常告警处理完后风险解除，状态转为观察中
        al = self.alert_link_state(self.ear_tag)
        latest = al['latest']
        dys_alert = latest.get('dystocia')
        cru_alert = latest.get('crushed')
        dystocia_active = (dys_alert.get('status') != 'done') if dys_alert else bool(d['dystocia'])
        piglet_active = (cru_alert.get('status') != 'done') if cru_alert else bool(d['piglet_risk'])
        if not sees_sow:
            # 没画面 / 画面里没有猪：不推进状态，也不亮「正常」风险
            status = 'unknown'
            risk = 'unknown'
        else:
            if d['ended']:
                status = 'done'
            elif dystocia_active or piglet_active:
                status = 'farrowing' if d['born'] > 0 else 'toFarrow'
            elif al['handledAbnormal'] and d['born'] > 0:
                # 异常告警已人工处理完、产程还没结束：从「分娩中」转为「观察中」
                status = 'watch'
            elif d['born'] > 0:
                status = 'farrowing'
            else:
                status = 'toFarrow'
            risk = 'dystocia' if dystocia_active else ('pigletRisk' if piglet_active else 'normal')

        if not d['has_data']:
            note = '还没收到流水线推来的逐帧结果，档案里没有可展示的产仔数据。'
        elif not live or d['stalled']:
            note = (f"实时画面已中断约 {int(round(d['stale_s']))} 秒，没有当前画面，"
                    "状态与风险暂不判定。")
        elif not sees_sow:
            note = f"实时画面里没有识别到母猪（模型阶段「{stage_now or '未知'}」），不显示状态与风险。"
        elif d['ended']:
            note = (f"AI 在 {d['first_piglet_at']} 检出第一头，最后一次新增在 "
                    f"{d['end_hm']}，之后静默超过 {self.config['endSilenceMin']} 分钟，判定产程结束。")
        elif d['born'] > 0:
            note = (f"AI 在 {d['first_piglet_at']} 检出第一头，当前累计 {d['born']} 头，"
                    f"最近一次新增间隔 {d['last_gap_min']} 分钟，仍在计时。")
        else:
            note = f"AI 尚未检出第一头仔猪，当前阶段「{d['stage']}」。"

        row = {
            'id': self.ear_tag,
            'barn': PILOT['barn'],
            'pen': PILOT['pen'],
            'parity': d['parity'],
            'status': status,
            'risk': risk,
            'dueDate': '—',              # 预产期属于纸质档案，系统里没有来源，不编
            'gestation': None,
            'born': d['born'],
            'alive': None,               # 活仔/弱仔/死胎需要人工点检或更强的模型，当前不产出
            'weak': None,
            'stillborn': None,
            'camera': self.bindings.get(self.ear_tag, PILOT['camera']),
            'battery': None,             # 大华枪机没有电量上报
            'online': live,
            'firstPigletAt': d['first_piglet_full'] if d['first_piglet_ts'] else '',
            'lastPigletAt': full(d['last_birth_ts']) if d.get('last_birth_ts') else '',
            'durationMin': d['duration_min'],
            'ended': d['ended'],
            'model': '视觉识别模型',
            'note': note,
            'alertTotal': al['total'],
            'alertPending': al['pending'],
            'alertDone': al['done'],
            'alertHandled': bool(al['done']),
            'frames': d['frames'],
            'updatedAt': d['updated_at'],
        }
        rows = [row]
        # 手工添加的母猪：没有流水线识别数据，产仔/状态留空，明确标 manual
        for sw in self.sows_extra:
            sid = str(sw.get('id') or '').strip()
            if not sid or sid == self.ear_tag:
                continue
            rows.append({
                'id': sid,
                'barn': str(sw.get('barn') or PILOT['barn'])[:40],
                'pen': str(sw.get('pen') or '')[:40],
                'parity': sw.get('parity') or None,
                'status': 'unknown',
                'risk': 'unknown',          # 手工登记没有实时画面依据，风险同样显示「无数据」
                'dueDate': '—',
                'gestation': None,
                'born': None,
                'alive': None,
                'weak': None,
                'stillborn': None,
                'camera': self.bindings.get(sid, ''),
                'battery': None,
                'online': False,
                'firstPigletAt': '',
                'lastPigletAt': '',
                'durationMin': None,
                'ended': False,
                'model': '—',
                'note': '手工添加，暂无流水线识别数据，产仔数请人工核填。',
                'frames': 0,
                'updatedAt': '',
                'manual': True,
            })
        return {
            'sows': rows,
            'counts': {
                'total': len(rows),
                'farrowing': sum(1 for r in rows if r.get('status') == 'farrowing'),
                'toFarrow': sum(1 for r in rows if r.get('status') == 'toFarrow'),
                'watch': sum(1 for r in rows if r.get('status') == 'watch'),
                'risk': sum(1 for r in rows if r.get('risk') in ('dystocia', 'pigletRisk')),
                'done': sum(1 for r in rows if r.get('status') == 'done'),
            },
            'scope': {'mode': '单栏试点 + 手工登记', 'farm': PILOT['farm'],
                      'note': '流水线只接 1 路；手工登记的母猪无识别数据，需人工核填'},
        }

    def _outputs_root(self) -> Path | None:
        return self.outputs_dir if self.outputs_dir and self.outputs_dir.is_dir() else None

    def _read_json(self, p: Path):
        try:
            return json.loads(p.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            return None

    def _dataset_dirs(self) -> list[Path]:
        root = self._outputs_root()
        if not root:
            return []
        out = []
        for d in sorted(root.iterdir(), key=lambda p: p.name):
            if not d.is_dir():
                continue
            img = d / 'images'
            files = img if img.is_dir() else d
            if any(p.suffix.lower() in IMG_EXT for p in files.iterdir() if p.is_file()):
                out.append(d)
        return out

    def _labeled_index(self) -> dict[str, set]:
        """验收脚本产出的 results.jsonl 落在别的目录（如 outputs/verify），
        但里面的 image 字段指回被验收的图片集（outputs/prelabel/images/xxx.jpg）。
        按这个路径把标注数算回到真正的图片集上，免得数据集页显示“已标注 0”。
        用 set 按文件名去重：verify 和 verify_smoke 会重复跑到同一批图。"""
        root = self._outputs_root()
        idx: dict[str, set] = {}
        if not root:
            return idx
        for d in root.iterdir():
            p = d / 'results.jsonl'
            if not (d.is_dir() and p.is_file()):
                continue
            try:
                lines = p.read_text(encoding='utf-8').splitlines()
            except OSError:
                continue
            for line in lines:
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except ValueError:
                    continue
                parts = str(obj.get('image') or '').replace('\\', '/').split('/')
                if len(parts) >= 3 and parts[-2] == 'images':
                    idx.setdefault(parts[-3], set()).add(parts[-1])
        return idx

    def _verification_index(self) -> dict[str, dict]:
        """把 outputs/verify 这类「验收目录」的 summary.json 归到它实际验的那批图上。
        依据是 results.jsonl 里 image 字段的路径（outputs/prelabel/images/xxx.jpg）。"""
        root = self._outputs_root()
        idx: dict[str, dict] = {}
        if not root:
            return idx
        for d in root.iterdir():
            if not d.is_dir():
                continue
            s = self._read_json(d / 'summary.json')
            p = d / 'results.jsonl'
            if not isinstance(s, dict) or not p.is_file():
                continue
            target = None
            try:
                for line in p.read_text(encoding='utf-8').splitlines():
                    line = line.strip()
                    if not line:
                        continue
                    parts = str(json.loads(line).get('image') or '').replace('\\', '/').split('/')
                    if len(parts) >= 3 and parts[-2] == 'images':
                        target = parts[-3]
                        break
            except (OSError, ValueError):
                target = None
            if target:
                cand = {
                    'benchId': d.name,
                    'frames': s.get('frames'),
                    'avgLatencyMs': s.get('avg_latency_ms'),
                    'agreement': s.get('agreement_with_prelabel'),
                    'stageDistribution': s.get('stage_distribution'),
                    'model': '视觉识别模型',
                }
                # 同一批图可能被 verify（41 帧）和 verify_smoke（3 帧）都跑过，
                # 取帧数多的那次当正式验收结论，别让冒烟测试盖掉它。
                old = idx.get(target)
                if old is None or (cand.get('frames') or 0) > (old.get('frames') or 0):
                    idx[target] = cand
        return idx

    def datasets_payload(self) -> dict:
        root = self._outputs_root()
        rows, total_frames, total_bytes, total_labeled = [], 0, 0, 0
        labeled_idx = self._labeled_index()
        verified_idx = self._verification_index()
        for d in self._dataset_dirs():
            files = [p for p in (d / 'images').iterdir()
                     if p.is_file() and p.suffix.lower() in IMG_EXT] \
                if (d / 'images').is_dir() else \
                [p for p in d.iterdir() if p.is_file() and p.suffix.lower() in IMG_EXT]
            size, newest = 0, 0.0
            for p in files:
                try:
                    st = p.stat()
                except OSError:
                    continue
                size += st.st_size
                newest = max(newest, st.st_mtime)
            summary = self._read_json(d / 'summary.json') or {}
            ver = verified_idx.get(d.name)
            bench = {
                'frames': summary.get('frames') if summary else (ver or {}).get('frames'),
                'avgLatencyMs': summary.get('avg_latency_ms') if summary else (ver or {}).get('avgLatencyMs'),
                'agreement': summary.get('agreement_with_prelabel') if summary else (ver or {}).get('agreement'),
                'stageDistribution': (summary.get('stage_distribution') if summary else (ver or {}).get('stageDistribution')),
                'model': '视觉识别模型',
                'by': d.name if summary else (ver or {}).get('benchId'),
            } if (summary or ver) else None
            labels = d / 'results.jsonl'
            labels = d / 'results.jsonl'
            labeled = min(len(labeled_idx.get(d.name, ())), len(files))
            if labels.is_file():
                try:
                    own = sum(1 for line in labels.read_text(encoding='utf-8').splitlines() if line.strip())
                    labeled = min(max(labeled, own), len(files))
                except OSError:
                    pass
            total_frames += len(files)
            total_bytes += size
            total_labeled += labeled
            rows.append({
                'id': d.name,
                'name': d.name,
                'frames': len(files),
                'labeled': labeled,
                'sizeMb': round(size / 1048576.0, 2),
                'updated': full(newest) if newest else '—',
                'framesDirExists': (d / 'images').is_dir(),
                'summary': bench,
                'hasLog': (d / 'analysis.log').is_file(),
                'url': f'/api/datasets/{d.name}/frames',
            })
        rows.sort(key=lambda r: r['updated'], reverse=True)
        return {
            'datasets': rows,
            'totals': {
                'datasets': len(rows),
                'frames': total_frames,
                'labeled': total_labeled,
                'sizeMb': round(total_bytes / 1048576.0, 2),
            },
            'root': '已挂载' if root else '未挂载',
            'available': bool(root),
            'hint': '' if root else '没找到输出目录，请检查流水线的输出路径配置',
        }

    def _safe_dataset_dir(self, name: str) -> Path | None:
        if not name or '/' in name or '\\' in name or name.startswith('.'):
            return None
        root = self._outputs_root()
        if not root:
            return None
        d = root / name
        return d if d.is_dir() and d in self._dataset_dirs() else None

    def dataset_frames(self, name: str, limit: int = 60) -> list[dict] | None:
        d = self._safe_dataset_dir(name)
        if not d:
            return None
        src = d / 'images' if (d / 'images').is_dir() else d
        files = sorted((p for p in src.iterdir()
                        if p.is_file() and p.suffix.lower() in IMG_EXT),
                       key=lambda p: p.name)[-limit:]
        out = []
        for p in files:
            try:
                st = p.stat()
            except OSError:
                continue
            out.append({'name': p.name, 'size': st.st_size, 'mtime': full(st.st_mtime),
                        'url': f'/api/datasets/{name}/frame/{p.name}'})
        return out

    def dataset_frame_bytes(self, name: str, filename: str) -> tuple[bytes, str] | None:
        d = self._safe_dataset_dir(name)
        if not d or not filename or '/' in filename or '\\' in filename or filename.startswith('.'):
            return None
        for src in ([d / 'images'] if (d / 'images').is_dir() else []) + [d]:
            p = src / filename
            if p.is_file() and p.suffix.lower() in IMG_EXT:
                return p.read_bytes(), mimetypes.guess_type(p.name)[0] or 'image/jpeg'
        return None

    def _probe_vl(self) -> dict:
        """探一下 EC5500 上的推理服务，1 秒超时——探不到就老实说 offline。"""
        if not self.vl_api:
            return {'api': '', 'reachable': False, 'ok': False, 'error': '未配置 --vl-api'}
        base = self.vl_api
        out = {'api': base, 'reachable': False, 'ok': False, 'error': ''}
        try:
            with urllib.request.urlopen(base + '/healthz', timeout=1.0) as r:
                info = json.loads(r.read().decode('utf-8') or '{}')
            out.update({'reachable': True, 'ok': bool(info.get('ok')),
                        'modelPath': info.get('model') or '',
                        'dtype': info.get('dtype') or '',
                        'strategy': info.get('strategy') or '',
                        'uptimeS': info.get('uptime_s')})
        except (urllib.error.URLError, OSError, ValueError) as e:
            out['error'] = f'{type(e).__name__}: {e}'
        return out

    def _benchmarks(self) -> list[dict]:
        root = self._outputs_root()
        if not root:
            return []
        rows = []
        for d in sorted(root.iterdir(), key=lambda p: p.name):
            s = self._read_json(d / 'summary.json') if d.is_dir() else None
            if not isinstance(s, dict):
                continue
            agree = str(s.get('agreement_with_prelabel') or '')
            pct = None
            if '/' in agree:
                a, b = agree.split('/', 1)
                try:
                    pct = round(int(a) * 100.0 / int(b), 1) if int(b) else None
                except ValueError:
                    pct = None
            try:
                newest = (d / 'summary.json').stat().st_mtime
            except OSError:
                newest = 0
            rows.append({
                'id': d.name,
                'frames': s.get('frames'),
                'parsedOk': s.get('parsed_ok'),
                'parseFail': s.get('parse_fail'),
                'avgLatencyMs': s.get('avg_latency_ms'),
                'agreement': agree,
                'agreementPct': pct,
                'stageDistribution': s.get('stage_distribution') or {},
                'pigletCountMean': s.get('piglet_count_mean'),
                'model': '视觉识别模型',
                'promptChars': s.get('prompt_chars'),
                'updated': full(newest) if newest else '—',
            })
        rows.sort(key=lambda r: r['updated'], reverse=True)
        return rows

    def models_payload(self) -> dict:
        d = self.derive()
        probe = self._probe_vl()
        live = d['stale_s'] < 60
        benches = self._benchmarks()
        main_bench = next((b for b in benches if b['id'] == 'verify'), benches[0] if benches else None)
        return {
            'runtime': {
                # 模型名称与权重路径不对外返回：页面和接口统一只说「视觉识别模型」
                'name': '视觉识别模型',
                'status': 'online' if probe['ok'] else ('offline' if probe['reachable'] or probe['error'] else 'unknown'),
                'api': probe['api'],
                'dtype': probe.get('dtype', ''),
                'strategy': probe.get('strategy', ''),
                'uptimeS': probe.get('uptimeS'),
                'error': probe['error'],
                # 这两个来自流水线本身，不依赖推理服务是否在线
                'pipelineOnline': live,
                'lastSeen': full(self.last_seen) if self.last_seen else None,
                'framesAnalyzed': self.counters.get('analyzed', 0),
                'avgLatencyS': d['latency_s'] or None,
                'source': d['source'],
                'capability': {
                    'bbox': False,
                    'note': '当前只输出阶段/头数/难产/压仔四个字段，没有检测框，所以前端不画 bbox',
                },
            },
            'benchmarks': benches,
            'mainBenchmark': main_bench,
            # 验收的“标准答案”到底是哪来的——这决定了 24.4% 能不能叫准确率
            'labelSource': {
                'file': 'outputs/prelabel/analysis.log',
                'origin': 'pipeline',
                'humanVerified': False,
                'evidence': ('格式与 outputs/live/analysis.log 完全一致（均为 stream_analyze.py '
                             '拼出的「🚨[压仔] 阶段:X 仔猪:N头」），且每个目录都是 N 张图配 N 行日志'),
                'note': '所以页面上的「一致率」是两轮模型输出的一致率，不等于准确率；要准确率必须人工抽检',
            },
            'device': live_device_profile(),
            'training': {
                'supported': False,
                'reason': training_reason(),
                'source': 'DEPLOY_EC5500.md 第 6 节',
            },
        }


class Auth:
    """单账号登录：密码只存 sha256(salt+pass)，token 是 HMAC 签名的无状态票据。

    放 auth.json 在 data_dir 里（{"user","salt","hash","secret"}），第一次启动自动建。
    无状态的好处：服务重启、断电恢复都不用重新登录，也不需要 session 表。
    """

    def __init__(self, data_dir: Path, enabled: bool = True):
        self.enabled = enabled
        self.path = data_dir / AUTH_FILE
        self.lock = threading.RLock()
        self.fails: dict[str, dict] = {}
        self._created = False
        self.from_env = False
        self.data = self._load()
        self._auth_sig = self._auth_file_sig()

    def _auth_file_sig(self):
        try:
            st = self.path.stat()
            return (st.st_mtime_ns, st.st_size)
        except OSError:
            return None

    def _refresh(self) -> None:
        """命令行改了 auth.json 后，运行中的服务下一次请求就认新密码，不用重启。"""
        if self._auth_file_sig() == self._auth_sig:
            return
        with self.lock:
            if self._auth_file_sig() == self._auth_sig:
                return
            try:
                d = json.loads(self.path.read_text(encoding='utf-8'))
                if isinstance(d, dict) and isinstance(d.get('users'), dict) and d['users']:
                    self.data = d
                    self._auth_sig = self._auth_file_sig()
            except (OSError, ValueError):
                pass

    # -------------------------------------------------------- 存储
    def _load(self) -> dict:
        d: dict = {}
        if self.path.is_file():
            try:
                d = json.loads(self.path.read_text(encoding='utf-8'))
            except (OSError, ValueError):
                d = {}
        changed = False
        if not d.get('secret'):
            d['secret'] = secrets.token_hex(32)
            changed = True
        # 迁移：老格式只有单个 user/salt/hash，转成 users 字典
        if not isinstance(d.get('users'), dict):
            d['users'] = {}
            changed = True
        if d.get('user') and d.get('hash') and d['user'] not in d['users']:
            d['users'][d['user']] = {'salt': d.get('salt') or '',
                                     'hash': d['hash'], 'role': 'admin', 'name': '管理员'}
            changed = True
        if not d['users']:
            d['user'] = DEFAULT_USER
            d['salt'] = secrets.token_hex(8)
            d['hash'] = self._hash(DEFAULT_PASS, d['salt'])
            d['users'][DEFAULT_USER] = {'salt': d['salt'], 'hash': d['hash'],
                                        'role': 'admin', 'name': '管理员'}
            self._created = True
            changed = True
        elif (os.environ.get('PIG_PW') or os.environ.get('PIG_PASS')):
            u = d['users'].get(DEFAULT_USER)
            if u and self._hash(DEFAULT_PASS, u.get('salt') or '') != u.get('hash'):
                # 环境变量里给了新密码：以它为准（改 device.env 后重启即生效）
                u['salt'] = secrets.token_hex(8)
                u['hash'] = self._hash(DEFAULT_PASS, u['salt'])
                d['salt'], d['hash'] = u['salt'], u['hash']
                self.from_env = True
                changed = True
        if changed:
            self._save(d)
        return d

    def _save(self, d: dict) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix('.tmp')
            tmp.write_text(json.dumps(d, ensure_ascii=False, indent=1), encoding='utf-8')
            os.replace(tmp, self.path)
        except OSError:
            pass

    @staticmethod
    def _hash(pw: str, salt: str) -> str:
        return hashlib.sha256((salt + ':' + pw).encode('utf-8')).hexdigest()

    # -------------------------------------------------------- 校验
    def verify(self, user: str, pw: str) -> bool:
        self._refresh()
        # 用户名不存在也照样算一次哈希，别让响应快慢泄露“这个用户名存在”
        u = self.data.get('users', {}).get(user or '')
        salt = (u or {}).get('salt') or ''
        got = self._hash(pw, salt)
        return bool(u) and hmac.compare_digest(got, u.get('hash') or '')

    def issue(self, user: str) -> tuple[str, dict]:
        now = int(time.time())
        payload = {'u': user, 'iat': now, 'exp': now + AUTH_TTL_S}
        raw = json.dumps(payload, separators=(',', ':')).encode('utf-8')
        body = base64.urlsafe_b64encode(raw).decode('ascii').rstrip('=')
        sig = hmac.new(self.data['secret'].encode('utf-8'), body.encode('ascii'),
                       hashlib.sha256).hexdigest()
        return f'{body}.{sig}', payload

    def check(self, token: str) -> dict | None:
        self._refresh()
        if not token or '.' not in token:
            return None
        body, _, sig = token.rpartition('.')
        if not body:
            return None
        want = hmac.new(self.data['secret'].encode('utf-8'), body.encode('utf-8'),
                        hashlib.sha256).hexdigest()
        if not hmac.compare_digest(sig, want):
            return None
        try:
            pad = '=' * (-len(body) % 4)
            payload = json.loads(base64.urlsafe_b64decode(body + pad))
        except (ValueError, TypeError):
            return None
        if not isinstance(payload, dict):
            return None
        if int(payload.get('exp') or 0) < time.time():
            return None
        if payload.get('u') not in self.data.get('users', {}):
            return None
        return payload

    # -------------------------------------------------------- 失败限流
    def _bucket(self, ip: str) -> dict:
        now = time.time()
        st = self.fails.get(ip)
        if st is None or now - st['last'] > AUTH_FAIL_RESET_S:
            st = {'count': 0, 'last': now, 'until': 0.0}
            self.fails[ip] = st
        return st

    def wait_s(self, ip: str) -> int:
        st = self.fails.get(ip)
        if not st:
            return 0
        return max(0, int(st['until'] - time.time() + 0.999))

    def fail(self, ip: str) -> int:
        with self.lock:
            st = self._bucket(ip)
            now = time.time()
            st['count'] += 1
            st['last'] = now
            if st['count'] >= AUTH_FAIL_FREE:
                over = st['count'] - AUTH_FAIL_FREE
                st['until'] = now + min(AUTH_LOCK_MAX_S, AUTH_LOCK_BASE_S * (2 ** over))
            return st['count']

    def ok(self, ip: str) -> None:
        with self.lock:
            self.fails.pop(ip, None)

    def set_password(self, user: str, new: str) -> None:
        with self.lock:
            u = self.data['users'].get(user)
            if not u:
                return
            u['salt'] = secrets.token_hex(8)
            u['hash'] = self._hash(new, u['salt'])
            if user == DEFAULT_USER:
                self.data['salt'], self.data['hash'] = u['salt'], u['hash']
            self._save(self.data)

    def role_of(self, user: str) -> str:
        return (self.data.get('users', {}).get(user) or {}).get('role') or ''

    def list_users(self) -> list:
        return [{'user': k, 'role': v.get('role') or 'user', 'name': v.get('name') or k}
                for k, v in sorted(self.data.get('users', {}).items())]

    def add_user(self, user: str, pw: str, role: str = 'user', name: str = '') -> str:
        user = (user or '').strip()
        if not user:
            return '请填账号'
        if len(pw or '') < 6:
            return '密码至少 6 位'
        if len(user) > 32:
            return '账号过长'
        with self.lock:
            if user in self.data['users']:
                return '该账号已存在'
            salt = secrets.token_hex(8)
            self.data['users'][user] = {'salt': salt, 'hash': self._hash(pw, salt),
                                       'role': 'admin' if role == 'admin' else 'user',
                                       'name': (name or user)[:32]}
            self._save(self.data)
        return ''

    def del_user(self, user: str) -> str:
        with self.lock:
            users = self.data['users']
            if user not in users:
                return '账号不存在'
            if user == DEFAULT_USER:
                return '默认管理员不能删除'
            admins = [k for k, v in users.items() if v.get('role') == 'admin']
            if users[user].get('role') == 'admin' and len(admins) <= 1:
                return '至少要保留一个管理员'
            users.pop(user)
            self._save(self.data)
        return ''


class LiveStream:
    """一路 ffmpeg 转码，多个浏览器共用。

    要点有三个，都是踩过的坑：
    1. ffmpeg 输出的是「一长串首尾相连的 JPEG」，不是单帧，必须按 SOI/EOI
       (FFD8…FFD9) 切开再分发，否则浏览器拿到的是坏图。
    2. 每个订阅者一个长度 2 的队列，满了就丢旧帧。不能无限缓冲——网络一慢
       画面就会越看越延迟，最后变成在看半分钟前。
    3. 没人看了要把 ffmpeg 杀掉。不杀的话它会一直占着摄像头的那路 RTSP 会话，
       现场摄像头的并发连接数是有上限的。
    """

    BOUNDARY = '--pigmjpeg'

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.subs: list[queue.Queue] = []
        self.proc: subprocess.Popen | None = None
        self.source = ''
        self.error = ''
        self.frames = 0
        self.last_frame_at = 0.0
        self._idle_since = 0.0
        self._watchdog: threading.Thread | None = None
        self.started_at = 0.0
        self._restarts = 0

    # ------------------------------------------------------------ 对外
    def subscribe(self, source: str) -> queue.Queue | None:
        if not source:
            return None
        q: queue.Queue = queue.Queue(maxsize=2)
        with self.lock:
            if source != self.source or not self._alive():
                self._restart_locked(source)
            self.subs.append(q)
            self._idle_since = 0.0
        self._ensure_watchdog()
        return q

    def unsubscribe(self, q: queue.Queue) -> None:
        with self.lock:
            try:
                self.subs.remove(q)
            except ValueError:
                pass
            if not self.subs:
                self._idle_since = time.time()

    def status(self) -> dict:
        with self.lock:
            now = time.time()
            # 有没有真的出帧，和「进程还在不在」是两回事：ffmpeg 会连上 RTSP
            # 却一帧不给（摄像头被别的会话占着时就是这样）。所以单独算出帧年龄。
            age = (now - self.last_frame_at) if self.last_frame_at else None
            return {
                'running': self._alive(),
                'source': self.source,
                'viewers': len(self.subs),
                'frames': self.frames,
                'fps': LIVE_FPS,
                'width': LIVE_WIDTH,
                'last_frame_age_s': round(age, 1) if age is not None else None,
                'frame_ok': bool(age is not None and age <= LIVE_STALL_S),
                'error': self.error,
            }

    # ------------------------------------------------------------ 内部
    def _alive(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def _restart_locked(self, source: str) -> None:
        self._stop_locked()
        self.source = source
        self.error = ''
        self.frames = 0
        self.last_frame_at = 0.0
        self.started_at = time.time()
        cmd = ['ffmpeg', '-nostdin', '-loglevel', 'error']
        if source.startswith(('rtsp://', 'rtsps://')):
            cmd += ['-rtsp_transport', 'tcp']
            # EC5500 本地流枢纽 mediamtx 的 main 是 H265：用 Jetson 硬解再转 MJPEG
            if '127.0.0.1:8554/main' in source:
                cmd += ['-c:v', 'hevc_nvv4l2dec']
        elif not source.startswith(('http://', 'https://')):
            # 本地视频文件：循环播放并按原速喂，否则一秒就读完整个文件
            cmd += ['-stream_loop', '-1', '-re']
        cmd += ['-i', source, '-an',
                '-vf', f'scale={LIVE_WIDTH}:-2',
                '-r', str(LIVE_FPS), '-q:v', str(LIVE_QUALITY),
                '-f', 'mjpeg', '-']
        try:
            self.proc = subprocess.Popen(cmd, stdout=subprocess.PIPE,
                                         stderr=subprocess.PIPE, bufsize=0)
        except OSError as e:
            self.proc = None
            self.error = f'ffmpeg 起不来：{e}'
            return
        threading.Thread(target=self._read_loop, args=(self.proc,),
                         name='pigapi-mjpeg', daemon=True).start()

    def _read_loop(self, proc: subprocess.Popen) -> None:
        buf = b''
        try:
            while True:
                chunk = proc.stdout.read(65536) if proc.stdout else b''
                if not chunk:
                    break
                buf += chunk
                while True:
                    s = buf.find(b'\xff\xd8')
                    if s < 0:
                        # 没找到帧头，只保留可能被切断的最后一个 0xFF
                        buf = buf[-1:] if buf.endswith(b'\xff') else b''
                        break
                    e = buf.find(b'\xff\xd9', s + 2)
                    if e < 0:
                        buf = buf[s:]
                        break
                    jpg = buf[s:e + 2]
                    buf = buf[e + 2:]
                    if len(jpg) > 200:      # 太小的不是完整帧，丢掉
                        self._publish(jpg)
        except (OSError, ValueError):
            pass
        finally:
            self._finish(proc)

    def _publish(self, jpg: bytes) -> None:
        with self.lock:
            self.frames += 1
            self.last_frame_at = time.time()
            self._restarts = 0
            subs = list(self.subs)
        for q in subs:
            try:
                q.put_nowait(jpg)
            except queue.Full:
                try:
                    q.get_nowait()      # 丢旧帧，保证看到的是「现在」
                except queue.Empty:
                    pass
                try:
                    q.put_nowait(jpg)
                except queue.Full:
                    pass

    def _finish(self, proc: subprocess.Popen) -> None:
        with self.lock:
            if proc is not self.proc:
                return                  # 已经被 _stop_locked 换掉了，不用管
            self.proc = None
            if not self.error:
                err = ''
                try:
                    err = (proc.stderr.read() or b'').decode('utf-8', 'replace').strip()
                except (OSError, ValueError):
                    pass
                tail = err.splitlines()[-1] if err else ''
                self.error = (tail or f'ffmpeg 退出（code {proc.poll()}）')[:300]
            subs, self.subs = list(self.subs), []
        for q in subs:
            try:
                q.put_nowait(None)      # 通知所有观看者这条流结束了
            except queue.Full:
                pass

    def _stop_locked(self) -> None:
        p = self.proc
        self.proc = None
        if p is None:
            return
        if p.poll() is None:
            try:
                p.kill()
            except OSError:
                pass
        try:
            p.wait(timeout=2)
        except Exception:               # noqa: BLE001
            pass

    def _ensure_watchdog(self) -> None:
        if self._watchdog and self._watchdog.is_alive():
            return
        self._watchdog = threading.Thread(target=self._watch, name='pigapi-mjpeg-idle',
                                          daemon=True)
        self._watchdog.start()

    def _watch(self) -> None:
        while True:
            time.sleep(5)
            with self.lock:
                if self.subs:
                    # ffmpeg 偶尔会「连上了但一帧不给」（摄像头同时在给别的会话出流时会这样），
                    # 只看 idle 不够：观看者会一直对着黑屏，浏览器也不会自己重连。
                    base = max(self.last_frame_at, self.started_at)
                    if self._alive() and base and time.time() - base > LIVE_STALL_S:
                        if self._restarts < LIVE_STALL_RETRY:
                            self._restarts += 1
                            self._restart_locked(self.source)
                            self.error = f'{int(LIVE_STALL_S)} 秒没有画面，重启推流（第 {self._restarts} 次）'
                        else:
                            # 不能永久放弃：摄像机偶发「给了会话却一帧不给」，等一会自己会好。
                            # 以前这里把 last_frame_at 刷成 now 之后就再也不重试，页面从此黑屏，
                            # 只能靠刷新页面（新订阅）才恢复。现在改成每 60 秒再试一次。
                            if time.time() - self.last_frame_at > 60.0:
                                self._restarts += 1
                                self._restart_locked(self.source)
                                self.error = f'{int(LIVE_STALL_S)} 秒没有画面，重启推流（第 {self._restarts} 次）'
                    continue
                if self._idle_since and time.time() - self._idle_since > LIVE_IDLE_S:
                    self._stop_locked()
                    self.source = ''
                    self.error = ''
                    self._idle_since = 0.0
                if not self._alive():
                    return              # 没订阅也没进程，线程退出，下次有人看再起


STREAM = LiveStream()          # 可见光
STREAM_IR = LiveStream()       # 热成像（红外），双光摄像机的第二路通道


class Recorder:
    """常驻分段录制：把视频源原样 copy 成 mp4，每段默认 10 分钟。

    和 LiveStream 不同，录制不依赖观看者，线程常驻；但同样遵守「摄像头会话
    有限」这条约束：同一时间只拉一路，退出后 5 秒重试，连续失败退避到 60 秒。
    用 PIG_RECORD=0 可整体关闭，PIG_RECORD_SEG 调分段秒数。
    """

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.store = None
        self.dir = None
        self.proc: subprocess.Popen | None = None
        self.source = ''
        self.error = ''
        self.fails = 0
        self.started_at = 0.0
        self._next_try = 0.0
        self._errf = None
        self._thread: threading.Thread | None = None
        self._stopped = False

    # ------------------------------------------------------------ 对外
    def ensure(self, store) -> None:
        """服务启动时调用一次，起后台录制线程。"""
        if self._thread is not None:
            return
        self.store = store
        self.dir = store.recordings_dir()
        if not RECORD_ENABLED:
            return
        self._thread = threading.Thread(target=self._run, name='pigapi-recorder', daemon=True)
        self._thread.start()

    def stop(self) -> None:
        with self.lock:
            self._stopped = True
            self._stop_locked()

    def brief(self) -> dict:
        with self.lock:
            alive = self.proc is not None and self.proc.poll() is None
            return {
                'enabled': RECORD_ENABLED,
                'running': alive,
                'segmentSec': RECORD_SEG_S,
                'fails': self.fails,
                'error': self.error,
            }

    # ------------------------------------------------------------ 线程
    def _run(self) -> None:
        while True:
            time.sleep(1.0)
            try:
                with self.lock:
                    if self._stopped:
                        return
                    self._tick_locked()
            except Exception as e:      # noqa: BLE001  录制线程不能静默死掉
                with self.lock:
                    self.error = f'录制线程异常：{e}'
                print(f'[pigapi] 录像线程异常：{e}', flush=True)

    def _want_source(self) -> str:
        # 和实时画面同一优先级：页面里配的 config.source > 流水线上报的 source
        if not self.store:
            return ''
        cfg = str(self.store.config.get('source') or '').strip()
        if cfg:
            return cfg
        return str(self.store._pipeline_status().get('source') or '').strip()

    def _tick_locked(self) -> None:
        src = self._want_source()
        if self.proc is not None and self.proc.poll() is not None:
            self._finished_locked()
        if self.proc is not None and src and src != self.source:
            # 页面里换了视频源：先收掉旧进程，隔 2 秒再按新源起。
            # 不在同一次 tick 里立刻重拉：刚 TerminateProcess 完马上 spawn 新 ffmpeg
            # 实测会出现子进程 0.2 秒后以 code 5 直接退出，错开一拍就稳。
            print(f'[pigapi] 录像源变了，重启：{_mask_src(self.source)} -> {_mask_src(src)}', flush=True)
            self._stop_locked()
            self._next_try = time.time() + 2.0
            return
        if not src:
            if self.proc is None:
                self.error = '没有视频源（先在「参数设置」里填实时画面源，或让流水线上报 source）'
            return
        if self.proc is None and time.time() >= self._next_try:
            self._start_locked(src)

    def _start_locked(self, src: str) -> None:
        d = self.dir
        try:
            d.mkdir(parents=True, exist_ok=True)
            # stderr 落文件：既不占管道缓冲，又能在出错时把 ffmpeg 最后一句带出来
            self._errf = open(d / '_recorder.log', 'wb')
        except OSError as e:
            self.error = f'录像目录不可写：{e}'
            self._fails_locked()
            return
        cmd = ['ffmpeg', '-nostdin', '-loglevel', 'error']
        if src.startswith(('rtsp://', 'rtsps://')):
            cmd += ['-rtsp_transport', 'tcp']
        cmd += ['-i', src, '-map', '0:v:0', '-an', '-c:v', 'copy',
                '-f', 'segment', '-segment_time', str(RECORD_SEG_S),
                '-reset_timestamps', '1', '-strftime', '1',
                '-segment_format', 'mp4', '%Y%m%d_%H%M%S.mp4']
        try:
            # cwd 到录像目录 + 相对文件名：中文路径也能被 ffmpeg 正确处理
            self.proc = subprocess.Popen(cmd, cwd=str(d), stdin=subprocess.DEVNULL,
                                         stdout=subprocess.DEVNULL, stderr=self._errf)
        except OSError as e:
            self.proc = None
            self._close_errf()
            self.error = f'ffmpeg 起不来：{e}'
            self._fails_locked()
            return
        self.source = src
        self.error = ''
        self.fails = 0
        self.started_at = time.time()
        print(f'[pigapi] 录像开始：ffmpeg pid={self.proc.pid} 每 {RECORD_SEG_S} 秒一段', flush=True)

    def _fails_locked(self) -> None:
        self.fails += 1
        # 5、10、20、40、60 秒退避：偶发断开很快回来，真连不上也不疯狂拉流
        self._next_try = time.time() + min(60.0, 5.0 * (2 ** min(self.fails - 1, 4)))

    def _close_errf(self) -> None:
        f, self._errf = self._errf, None
        if f is not None:
            try:
                f.close()
            except OSError:
                pass

    def _finished_locked(self) -> None:
        proc = self.proc
        self.proc = None
        code = proc.poll() if proc is not None else None
        self._close_errf()
        tail = ''
        try:
            lines = (self.dir / '_recorder.log').read_bytes()[-400:].decode('utf-8', 'replace').strip().splitlines()
            tail = _mask_src(lines[-1] if lines else '')
        except (OSError, AttributeError):
            tail = ''
        ran = time.time() - self.started_at if self.started_at else 0.0
        if isinstance(code, int) and code > 0x7FFFFFFF:
            code -= 0x100000000     # Windows 崩溃码按无符号返回，转成更易读的负数
        if ran > 60:
            self.fails = 0          # 正常跑了一阵才挂，不算连续失败
        self.error = (tail or f'ffmpeg 退出（code {code}）')[:300]
        self._fails_locked()
        print(f'[pigapi] 录像进程退出 code={code} ran={ran:.1f}s err={tail or "-"}', flush=True)

    def _stop_locked(self) -> None:
        p = self.proc
        self.proc = None
        if p is not None and p.poll() is None:
            try:
                p.terminate()
                p.wait(timeout=3)
            except Exception:       # noqa: BLE001
                try:
                    p.kill()
                except OSError:
                    pass
        self._close_errf()


def _mask_src(url: str) -> str:
    """日志/错误里隐藏 rtsp 地址中的密码（rtsp://user:pass@host → rtsp://user:***@host）。"""
    return re.sub(r'(//[^:/@\s]+:)[^@/\s]+@', r'\1***@', str(url or ''))


def _src_host_port(src: str):
    """从 rtsp/http 地址里取 (host, port)；本地文件等非网络地址返回 None。"""
    src = str(src or '').strip()
    if not src:
        return None
    try:
        u = urlparse(src)
    except ValueError:
        return None
    scheme = (u.scheme or '').lower()
    if scheme not in ('rtsp', 'rtsps', 'http', 'https'):
        return None
    host = u.hostname
    if not host:
        return None
    default_port = 554 if scheme in ('rtsp', 'rtsps') else (443 if scheme == 'https' else 80)
    try:
        port = int(u.port or default_port)
    except ValueError:
        port = default_port
    return host, port


RECORDER = Recorder()


class Handler(BaseHTTPRequestHandler):
    store: Store = None  # type: ignore[assignment]
    verbose = False
    user = ''            # 当前请求已通过鉴权的用户名
    ingest_key = ''      # 非空时，/api/ingest 必须带对 X-Ingest-Key

    # ------------------------------------------------------------ 工具
    def _cors(self) -> None:
        self.send_header('Access-Control-Allow-Origin', '*')
        self.send_header('Access-Control-Allow-Methods', 'GET, POST, OPTIONS')
        # 带上 Authorization，否则跨源（直连 8081）时浏览器会先拦掉这个头
        self.send_header('Access-Control-Allow-Headers', 'Content-Type, Authorization, X-Auth-Token')
        self.send_header('Access-Control-Max-Age', '600')
        self.send_header('Cache-Control', 'no-store')

    def _json(self, obj, status: int = 200) -> None:
        if getattr(self, '_scrub_model', False):
            obj = scrub_model(obj)
        body = json.dumps(obj, ensure_ascii=False).encode('utf-8')
        self._write(body, 'application/json; charset=utf-8', status)

    def _bytes(self, data: bytes, ctype: str, status: int = 200) -> None:
        self._write(data, ctype, status)

    def _write(self, body: bytes, ctype: str, status: int) -> None:
        # 手机切网/锁屏会把连接掐掉，写失败只影响这一次请求，不能让异常刷满日志
        try:
            self.send_response(status)
            self.send_header('Content-Type', ctype)
            self.send_header('Content-Length', str(len(body)))
            self._cors()
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _send_video(self, p) -> None:
        """按 Range 分片发 mp4。<video> 拖动进度条依赖 206 响应。"""
        try:
            size = p.stat().st_size
        except OSError:
            self._json({'error': '录像读不到'}, 404); return
        rng = (self.headers.get('Range') or '').strip()
        start, end = 0, size - 1
        partial = False
        if rng.startswith('bytes='):
            try:
                a, b = rng[6:].split('-', 1)
                if a:
                    start = int(a)
                if b:
                    end = min(int(b), size - 1)
                if start > end or start >= size:
                    start, end = 0, size - 1
                else:
                    partial = True
            except (ValueError, IndexError):
                start, end = 0, size - 1
        length = end - start + 1
        try:
            if partial:
                self.send_response(206)
                self.send_header('Content-Range', f'bytes {start}-{end}/{size}')
            else:
                self.send_response(200)
            self.send_header('Content-Type', 'video/mp4')
            self.send_header('Accept-Ranges', 'bytes')
            self.send_header('Content-Length', str(length))
            self._cors()
            self.end_headers()
            with p.open('rb') as f:
                f.seek(start)
                left = length
                while left > 0:
                    chunk = f.read(min(262144, left))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    left -= len(chunk)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def log_message(self, fmt, *args):  # noqa: A003
        if self.verbose:
            print(f"[pigapi] {self.address_string()} {fmt % args}", flush=True)

    # ------------------------------------------------------------ 鉴权
    def _token(self) -> str:
        """token 三处取：Authorization 头（正常请求）、?token=（<img> 没法带头）、
        X-Auth-Token（极少数代理会吃掉 Authorization）。"""
        head = self.headers.get('Authorization') or ''
        if head[:7].lower() == 'bearer ':
            return head[7:].strip()
        q = parse_qs(urlparse(self.path).query).get('token')
        if q:
            return q[0]
        return (self.headers.get('X-Auth-Token') or '').strip()

    def _guard(self, path: str) -> bool:
        """返回 True 表示放行；False 表示已经回了 401，调用方直接 return。"""
        # 流水线是无人值守的，不能让它去登录：给它一条独立通道，
        # 配了 --ingest-key 就必须带对密钥，没配就按内网信任放行（README 已写明）。
        if path == '/api/ingest':
            if not self.ingest_key:
                return True
            got = (self.headers.get('X-Ingest-Key') or
                   (parse_qs(urlparse(self.path).query).get('key') or [''])[0])
            if hmac.compare_digest(str(got), self.ingest_key):
                return True
            self._json({'error': 'unauthorized', 'detail': 'ingest key 不对'}, 401)
            return False
        # 流水线要拿热成像画面自己算指标，又不能让这台摄像机同时开两路会话
        # （热成像通道只吃一路，第二路连上了也是一帧不给）。所以画面统一由这里
        # 出，流水线用 ingest 密钥订阅本机的流：只放行 127.0.0.1 + 正确的 key。
        if path.startswith('/api/live/stream') and self.ingest_key:
            local = self.client_address[0] in ('127.0.0.1', '::1', '::ffff:127.0.0.1')
            got = (parse_qs(urlparse(self.path).query).get('key') or [''])[0]
            if local and hmac.compare_digest(str(got), self.ingest_key):
                return True
        a = self.store.auth
        if not a.enabled or path in ('/api/health', '/api/login', '/', '/api'):
            return True
        got = a.check(self._token())
        if got:
            self.user = got['u']
            return True
        self._json({'error': 'unauthorized', 'needLogin': True}, 401)
        return False

    # ------------------------------------------------------------ 实时画面
    def _live_source(self, cam_id: str = '') -> str:
        """画面源优先级：页面指定的摄像头 > 参数设置里的 config.source > 流水线上报的 source。

        指定了 cam_id 就按「摄像头管理」里登记的地址取（默认那台仍走 config.source）；
        这样不接流水线（只放摄像头）也能看画面，接了流水线就默认跟着它走。
        """
        cid = str(cam_id or '').strip()
        if cid:
            return self.store.camera_source(cid)
        cfg = str(self.store.config.get('source') or '').strip()
        if cfg:
            return cfg
        return str(self.store._pipeline_status().get('source') or '').strip()

    def _live_thermal_source(self, cam_id: str = '') -> str:
        """热成像（红外）画面源：配了就用配的，没配就从可见光源推导。

        大华双光机把热成像放在同一地址的 channel=2（实测 ch1 2688×1520 可见光、
        ch2 1280×720 热成像、ch3 直接 403），所以只换 channel 就能取到，鉴权一致。
        subtype 钉成 0：热成像辅码流是 hevc 352×288，太小，还要多挂一个解码器。
        """
        cid = str(cam_id or '').strip()
        if not cid or cid == PILOT['camera']:
            cfg = str(self.store.config.get('sourceThermal') or '').strip()
            if cfg:
                return cfg
        src = self._live_source(cid)
        if not src or 'channel=' not in src:
            return ''
        src = re.sub(r'channel=\d+', 'channel=2', src)
        src = re.sub(r'subtype=\d+', 'subtype=0', src)
        return src

    def _mjpeg(self, stream: 'LiveStream' = None, source: str = None) -> None:
        """multipart/x-mixed-replace 长连接，浏览器 <img src> 直接就能播。"""
        stream = stream or STREAM
        src = self._live_source() if source is None else source
        if not src:
            self._json({'error': 'no source',
                        'detail': '没有视频源：在「参数配置」里填实时画面源，'
                                  '或者让流水线正常上报 source'}, 503)
            return
        sub = stream.subscribe(src)
        if sub is None:
            self._json({'error': 'no source'}, 503)
            return
        self.close_connection = True
        try:
            # MJPEG 只保留最新帧：小发送缓冲 + 不攒包，客户端慢时尽早背压，
            # 让订阅队列丢旧帧而不是把十几秒视频攒在内核缓冲里
            self.connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            self.connection.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 65536)
        except OSError:
            pass
        try:
            self.send_response(200)
            self.send_header('Content-Type',
                             'multipart/x-mixed-replace; boundary=%s' % stream.BOUNDARY)
            self.send_header('Cache-Control', 'no-store, no-cache, must-revalidate, max-age=0')
            self.send_header('Pragma', 'no-cache')
            self.send_header('Connection', 'close')
            self.send_header('Access-Control-Allow-Origin', '*')
            self.end_headers()
        except (BrokenPipeError, ConnectionResetError):
            stream.unsubscribe(sub)
            return
        try:
            while True:
                try:
                    jpg = sub.get(timeout=15)
                except queue.Empty:
                    break           # 15 秒没有新帧：源断了或者被掐了，收尾
                if jpg is None:
                    break
                self.wfile.write(stream.BOUNDARY.encode() + b'\r\n')
                self.wfile.write(b'Content-Type: image/jpeg\r\n')
                self.wfile.write(b'Content-Length: %d\r\n\r\n' % len(jpg))
                self.wfile.write(jpg)
                self.wfile.write(b'\r\n')
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass                    # 关页面/切网都会走到这里，属于正常断开
        finally:
            stream.unsubscribe(sub)

    def _probe_source(self, src: str) -> dict:
        """在后台试一下这个地址能不能出画面（给「测试连接」按钮用）。

        现场最常见的失败是地址写错、端口不对、或者摄像头只允许一个会话，
        提前在这里给出人话原因，比让人对着黑屏猜要省事。
        """
        src = (src or '').strip()
        if not src:
            return {'ok': False, 'error': '地址为空'}
        if len(src) > SOURCE_MAX_LEN:
            return {'ok': False, 'error': f'地址太长（上限 {SOURCE_MAX_LEN} 字符）'}
        if not src.startswith(SOURCE_SCHEMES + ('/',)):
            return {'ok': False, 'error': '要以 rtsp:// / http:// 开头'}
        cmd = ['ffprobe', '-v', 'error', '-select_streams', 'v:0',
               '-show_entries', 'stream=codec_name,width,height',
               '-of', 'default=nw=1']
        if src.startswith(('rtsp://', 'rtsps://')):
            cmd[1:1] = ['-rtsp_transport', 'tcp']
        cmd.append(src)
        try:
            p = subprocess.run(cmd, capture_output=True, timeout=LIVE_PROBE_TIMEOUT_S)
        except subprocess.TimeoutExpired:
            return {'ok': False,
                    'error': f'{LIVE_PROBE_TIMEOUT_S:.0f} 秒内没拿到画面，检查地址、端口和网络'}
        except OSError as e:
            return {'ok': False, 'error': f'设备上没有 ffprobe：{e}'}
        out = (p.stdout or b'').decode('utf-8', 'replace')
        err = (p.stderr or b'').decode('utf-8', 'replace').strip()
        info = {}
        for line in out.splitlines():
            if '=' in line:
                k, v = line.split('=', 1)
                info[k.strip()] = v.strip()
        if p.returncode != 0 or not info.get('width'):
            why = err.splitlines()[-1] if err else '拿不到视频流'
            return {'ok': False, 'error': why[:200]}
        return {'ok': True, 'codec': info.get('codec_name'),
                'width': int(info['width']), 'height': int(info.get('height') or 0)}

    # ------------------------------------------------------------ 路由
    def do_OPTIONS(self):  # noqa: N802
        self.send_response(204)
        self._cors()
        self.end_headers()

    def do_GET(self):  # noqa: N802
        url = urlparse(self.path)
        path = url.path.rstrip('/') or '/'
        qs = parse_qs(url.query)
        s = self.store

        if not self._guard(path):
            return

        # 操作员拿到的响应里不留模型标识（客户只该看到"视觉分析"）
        try:
            self._scrub_model = s.auth.role_of(self.user) != 'admin'
        except Exception:
            self._scrub_model = False

        if path in ('/', '/api'):
            self._json({'name': 'pigapi', 'docs': '见 server/pigapi.py 顶部说明',
                        'endpoints': ['/api/health', '/api/dashboard', '/api/farrowing',
                                      '/api/alerts', '/api/birth-events',
                                      '/api/live/status', '/api/live/latest.jpg',
                                      '/api/live/stream.mjpg', '/api/live/stream-thermal.mjpg',
                                      '/api/live/stream/status',
                                      '/api/live/probe?url=', '/api/system',
                                      '/api/frames', '/api/sows', '/api/datasets', '/api/models',
                                      '/api/config', 'POST /api/ingest', 'POST /api/config']})
        elif path == '/api/health':
            # 这个接口故意不鉴权：前端要先靠它判断“到底要不要登录”
            self._json({'ok': True, 'time': now_str(), 'records': len(s.records),
                        'auth': s.auth.enabled})
        elif path == '/api/me':
            self._json({'ok': True, 'user': self.user, 'role': s.auth.role_of(self.user), 'ttl': AUTH_TTL_S})
        elif path == '/api/dashboard':
            self._json(s.dashboard())
        elif path == '/api/farrowing':
            self._json(s.farrowing())
        elif path == '/api/alerts':
            self._json(s.alerts_payload())
        elif path == '/api/birth-events':
            self._json(s.birth_events_payload((qs.get('filter') or ['all'])[0]))
        elif path == '/api/users':
            a = s.auth
            if a.role_of(self.user) != 'admin':
                self._json({'error': '只有管理员能查看账号'}, 403); return
            self._json({'users': a.list_users(), 'me': self.user})
        elif path == '/api/cameras':
            fresh = (qs.get('fresh') or [''])[0].lower() in ('1', 'true', 'yes')
            self._json(s.cameras_payload(fresh=fresh))
        elif path == '/api/alert/image':
            q = parse_qs(urlparse(self.path).query)
            aid = (q.get('id') or [''])[0]
            p = s.alert_image_path(aid)
            if p and p.is_file():
                self._bytes(p.read_bytes(), 'image/jpeg')
            else:
                self._json({'error': '这一条还没有配图'}, 404)
        elif path == '/api/prompt':
            if s.auth.role_of(self.user) != 'admin':
                self._json({'error': '只有管理员能查看提示词'}, 403); return
            self._json({'prompt': s.config.get('prompt') or '',
                        'active': s.active_prompt()})
        elif path == '/api/recordings':
            self._json(s.recordings_payload())
        elif path == '/api/recorder':
            self._json({'ok': True, **_recorder_state(s)})
        elif path == '/api/minio/days':
            self._json(_minio_days())
        elif path == '/api/minio/frames':
            self._json(_minio_frames((qs.get('date') or [''])[0], qs))
        elif path == '/api/minio/object':
            _data, _ctype = _minio_object((qs.get('key') or [''])[0])
            if _data is None:
                self._json({'error': '对象不存在'}, 404)
            else:
                self._bytes(_data, _ctype)
        elif path.startswith('/api/recording/'):
            p = s.recording_path(unquote(path[len('/api/recording/'):]))
            if not p:
                self._json({'error': '录像不存在'}, 404); return
            self._send_video(p)
        elif path == '/api/bindings':
            self._json({'bindings': dict(s.bindings)})
        elif path == '/api/config':
            if s.auth.role_of(self.user) != 'admin':
                self._json({'error': '只有管理员能查看配置'}, 403); return
            self._json({
                'config': dict(s.config),
                'defaults': dict(DEFAULT_CONFIG),
                'ranges': {k: list(v) for k, v in CONFIG_RANGES.items()},
            })
        elif path == '/api/live/status':
            self._json(s.live_status((qs.get('cam') or [''])[0]))
        elif path == '/api/system':
            self._json(s.system_info())
        elif path == '/api/live/latest.jpg':
            data = s.latest_bytes()
            if data:
                self._bytes(data, 'image/jpeg')
            else:
                self._json({'error': 'no frame yet'}, 404)
        elif path == '/api/live/stream.mjpg':
            cam_id = (qs.get('cam') or [''])[0]
            self._mjpeg(STREAM, self._live_source(cam_id))
        elif path == '/api/live/stream-thermal.mjpg':
            cam_id = (qs.get('cam') or [''])[0]
            self._mjpeg(STREAM_IR, self._live_thermal_source(cam_id))
        elif path == '/api/live/stream/status':
            cam_id = (qs.get('cam') or [''])[0]
            st = STREAM.status()
            st['thermal'] = STREAM_IR.status()
            st['thermalSource'] = self._live_thermal_source(cam_id)
            st['camera'] = cam_id or PILOT['camera']
            st['selectedSource'] = _mask_src(self._live_source(cam_id))
            self._json(st)
        elif path == '/api/live/probe':
            self._json(self._probe_source((qs.get('url') or [''])[0]))
        elif path == '/api/frames':
            # 脏参数不能让接口 500：夹在 1..2000
            try:
                limit = max(1, min(2000, int((qs.get('limit') or ['200'])[0])))
            except (TypeError, ValueError):
                limit = 200
            self._json({'frames': s.frames(limit)})
        elif path.startswith('/api/frames/'):
            got = s.frame_bytes(path.split('/', 3)[3])
            if got:
                self._bytes(got[0], got[1])
            else:
                self._json({'error': 'not found'}, 404)
        elif path == '/api/sows':
            self._json(s.sows_payload())
        elif path == '/api/datasets':
            self._json(s.datasets_payload())
        elif path == '/api/models':
            if s.auth.role_of(self.user) != 'admin':
                self._json({'error': '只有管理员能查看模型状态'}, 403); return
            self._json(s.models_payload())
        elif path.startswith('/api/datasets/'):
            parts = path.split('/', 4)          # ['', 'api', 'datasets', name, tail]
            name = parts[3] if len(parts) > 3 else ''
            tail = parts[4] if len(parts) > 4 else ''
            if tail == 'frames':
                try:
                    limit = max(1, min(500, int((qs.get('limit') or ['60'])[0])))
                except (TypeError, ValueError):
                    limit = 60
                got = s.dataset_frames(name, limit)
                self._json({'frames': got} if got is not None else
                           {'error': 'dataset not found', 'id': name},
                           200 if got is not None else 404)
            elif tail.startswith('frame/'):
                got = s.dataset_frame_bytes(name, tail[len('frame/'):])
                if got:
                    self._bytes(got[0], got[1])
                else:
                    self._json({'error': 'not found'}, 404)
            else:
                self._json({'error': 'not found', 'path': path}, 404)
        else:
            self._json({'error': 'not found', 'path': path}, 404)

    def _need_admin(self, a) -> bool:
        if a.role_of(self.user) != 'admin':
            self._json({'error': '只有管理员能执行此操作'}, 403)
            return False
        return True

    def do_POST(self):  # noqa: N802
        url = urlparse(self.path)
        path = url.path.rstrip('/')
        if not self._guard(path):
            return
        try:
            length = int(self.headers.get('Content-Length') or 0)
        except ValueError:
            self._json({'error': 'invalid content-length'}, 400)
            return
        if length > MAX_BODY_BYTES:
            self._json({'error': 'payload too large', 'limit': MAX_BODY_BYTES}, 413)
            return
        raw = self.rfile.read(length) if length else b'{}'
        try:
            body = json.loads(raw or b'{}')
        except json.JSONDecodeError:
            self._json({'error': 'invalid json'}, 400)
            return

        if path == '/api/login':
            a = self.store.auth
            ip = self.client_address[0]
            wait = a.wait_s(ip)
            if wait:
                self._json({'error': f'尝试次数过多，请 {wait} 秒后再试', 'retryAfter': wait}, 429)
                return
            user = str(body.get('user') or '').strip() if isinstance(body, dict) else ''
            pw = str(body.get('pass') or '') if isinstance(body, dict) else ''
            if not a.verify(user, pw):
                n = a.fail(ip)
                left = max(0, AUTH_FAIL_FREE - n)
                tip = (f'用户名或密码不对，还可以再试 {left} 次' if left else
                       '用户名或密码不对，已连续失败多次，稍后会临时锁定')
                self._json({'error': tip, 'fails': n, 'remaining': left}, 401)
                return
            a.ok(ip)
            token, payload = a.issue(user)
            self._json({'ok': True, 'token': token, 'user': user,
                        'role': a.role_of(user),
                        'exp': payload['exp'], 'ttl': AUTH_TTL_S})
        elif path == '/api/logout':
            # 无状态 token：服务端不留会话，这里只做语义应答，由前端丢掉 token
            self._json({'ok': True})
        elif path == '/api/password':
            a = self.store.auth
            old = str(body.get('old') or '') if isinstance(body, dict) else ''
            new = str(body.get('new') or '') if isinstance(body, dict) else ''
            if not a.verify(self.user, old):
                self._json({'error': '原密码不对'}, 400)
                return
            if len(new) < 6:
                self._json({'error': '新密码至少 6 位'}, 400)
                return
            a.set_password(self.user, new)
            token, payload = a.issue(self.user)
            self._json({'ok': True, 'token': token, 'ttl': AUTH_TTL_S})
        elif path == '/api/recorder':
            if not self._need_admin(self.store.auth):
                return
            store = self.store
            want = bool((body or {}).get('enabled', True))
            stop = store.data_dir / RECORDER_STOP_NAME
            try:
                if want:
                    if stop.exists():
                        stop.unlink()
                else:
                    stop.write_text(time.strftime('%Y-%m-%d %H:%M:%S'), encoding='utf-8')
            except OSError as e:
                self._json({'error': f'写开关文件失败：{e}'}, 500); return
            self._json({'ok': True, **_recorder_state(store)})
            return
        elif path == '/api/camera/add':
            if not self._need_admin(self.store.auth):
                return
            store = self.store
            cid = str((body or {}).get('id') or '').strip().upper()[:20]
            label = str((body or {}).get('label') or '').strip()[:40]
            rtsp = str((body or {}).get('rtsp') or '').strip()[:300]
            if not cid:
                self._json({'error': '请填摄像头编号'}, 400); return
            all_ids = {c.get('id') for c in (store.cameras if store.cameras else CAMERAS_DEFAULT)}
            if cid in all_ids:
                self._json({'error': '该编号已存在'}, 400); return
            if not store.cameras:
                store.cameras = [dict(c) for c in CAMERAS_DEFAULT]
            store.cameras.append({'id': cid, 'label': label or cid, 'rtsp': rtsp})
            store._save(force=True)
            self._json({'ok': True, 'camera': {'id': cid, 'label': label or cid, 'rtsp': rtsp}}); return
        elif path == '/api/camera/delete':
            if not self._need_admin(self.store.auth):
                return
            store = self.store
            cid = str((body or {}).get('id') or '').strip().upper()[:20]
            if not store.cameras:
                store.cameras = [dict(c) for c in CAMERAS_DEFAULT]
            if cid == PILOT['camera']:
                self._json({'error': '默认摄像头不能删除'}, 400); return
            before = len(store.cameras)
            store.cameras = [c for c in store.cameras if c.get('id') != cid]
            if len(store.cameras) == before:
                self._json({'error': '摄像头不存在'}, 404); return
            # 解绑指向该摄像头的猪
            for k in list(store.bindings):
                if store.bindings[k] == cid:
                    store.bindings.pop(k, None)
            store._save(force=True)
            self._json({'ok': True, 'id': cid}); return
        elif path == '/api/sow/add':
            if not self._need_admin(self.store.auth):
                return
            store = self.store
            sid = str((body or {}).get('id') or '').strip()[:40]
            barn = str((body or {}).get('barn') or '').strip()[:40]
            pen = str((body or {}).get('pen') or '').strip()[:40]
            try:
                parity = int((body or {}).get('parity') or 0)
            except (TypeError, ValueError):
                parity = 0
            if not sid:
                self._json({'error': '请填耳标号'}, 400); return
            if sid == store.ear_tag or any(x.get('id') == sid for x in store.sows_extra):
                self._json({'error': '该耳标号已存在'}, 400); return
            store.sows_extra.append({'id': sid, 'barn': barn, 'pen': pen, 'parity': parity})
            store._save(force=True)
            self._json({'ok': True, 'id': sid}); return
        elif path == '/api/sow/delete':
            if not self._need_admin(self.store.auth):
                return
            store = self.store
            sid = str((body or {}).get('id') or '').strip()[:40]
            if sid == store.ear_tag:
                self._json({'error': '流水线母猪不能删除'}, 400); return
            before = len(store.sows_extra)
            store.sows_extra = [x for x in store.sows_extra if x.get('id') != sid]
            if len(store.sows_extra) == before:
                self._json({'error': '母猪不存在'}, 404); return
            store.bindings.pop(sid, None)
            store._save(force=True)
            self._json({'ok': True, 'id': sid}); return
        elif path == '/api/user/add':
            a = self.store.auth
            if a.role_of(self.user) != 'admin':
                self._json({'error': '只有管理员能添加账号'}, 403); return
            u = str((body or {}).get('user') or '').strip()
            p = str((body or {}).get('pass') or '')
            role = 'admin' if (body or {}).get('role') == 'admin' else 'user'
            name = str((body or {}).get('name') or '').strip()
            err = a.add_user(u, p, role, name)
            if err:
                self._json({'error': err}, 400); return
            self._json({'ok': True, 'user': u, 'role': role}); return
        elif path == '/api/user/delete':
            a = self.store.auth
            if a.role_of(self.user) != 'admin':
                self._json({'error': '只有管理员能删除账号'}, 403); return
            u = str((body or {}).get('user') or '').strip()
            if u == self.user:
                self._json({'error': '不能删除当前登录的账号'}, 400); return
            err = a.del_user(u)
            if err:
                self._json({'error': err}, 400); return
            self._json({'ok': True, 'user': u}); return
        elif path == '/api/user/reset':
            a = self.store.auth
            if a.role_of(self.user) != 'admin':
                self._json({'error': '只有管理员能重置密码'}, 403); return
            u = str((body or {}).get('user') or '').strip()
            p = str((body or {}).get('pass') or '')
            if u not in a.data.get('users', {}):
                self._json({'error': '账号不存在'}, 404); return
            if len(p) < 6:
                self._json({'error': '密码至少 6 位'}, 400); return
            a.set_password(u, p)
            self._json({'ok': True, 'user': u}); return
        elif path == '/api/binding':
            if not self._need_admin(self.store.auth):
                return
            store = self.store
            sow = str((body or {}).get('sow') or '').strip()[:40]
            cam = str((body or {}).get('camera') or '').strip()[:40]
            valid = {c.get('id') for c in (store.cameras if store.cameras else CAMERAS_DEFAULT)}
            if not sow or not cam:
                self._json({'error': '缺少 sow 或 camera'}, 400); return
            if cam not in valid:
                self._json({'error': '摄像头不存在'}, 400); return
            store.bindings[sow] = cam
            store._save(force=True)
            self._json({'ok': True, 'sow': sow, 'camera': cam})
        elif path == '/api/prompt':
            if not self._need_admin(self.store.auth):
                return
            txt = str((body or {}).get('prompt') or '')
            if len(txt) > 8000:
                self._json({'error': '提示词不能超过 8000 个字符'}, 400); return
            self.store.set_prompt(txt)
            self._json({'ok': True, 'prompt': txt,
                        'file': str(self.store.prompt_file() or '')})
        elif path == '/api/config':
            if not self._need_admin(self.store.auth):
                return
            patch = body.get('config') if isinstance(body, dict) and 'config' in body else body
            try:
                applied = self.store.update_config(patch)
            except (TypeError, ValueError, AttributeError) as e:
                self._json({'error': 'invalid config', 'detail': str(e)}, 400)
                return
            self._json({'ok': True, 'applied': applied, 'config': dict(self.store.config)})
        elif path in ('/api/ingest', '/ingest'):
            n = self.store.ingest(body if isinstance(body, dict) else {'records': body})
            self._json({'ok': True, 'accepted': n})
        elif path.startswith('/api/alerts/') and path.endswith('/handle'):
            alert_id = path[len('/api/alerts/'):-len('/handle')]
            handler = str(body.get('handler') or '值班人员')
            note = str(body.get('note') or '')
            if self.store.handle_alert(alert_id, handler, note):
                self._json({'ok': True, 'id': alert_id})
            else:
                self._json({'error': 'alert not found', 'id': alert_id}, 404)
        else:
            self._json({'error': 'not found', 'path': path}, 404)


def main() -> None:
    ap = argparse.ArgumentParser(description='智慧母猪分娩后台数据服务')
    ap.add_argument('--host', default='0.0.0.0')
    ap.add_argument('--port', type=int, default=8081)
    ap.add_argument('--data-dir', default=str(Path(__file__).with_name('data')))
    ap.add_argument('--latest-image', default='',
                    help='最新一帧 jpg 路径，默认自动探测 EC5500 的 outputs/live/latest.jpg')
    ap.add_argument('--frames-dir', default='', help='抽帧图片目录（数据集用）')
    ap.add_argument('--outputs-dir', default='',
                    help='EC5500 的 qwen3vl/outputs 目录（数据集/验收结果从这里读），默认自动探测')
    ap.add_argument('--vl-api', default=os.environ.get('VL_API') or 'http://127.0.0.1:8000',
                    help='Qwen3-VL 推理服务地址，用于探活 /healthz（默认 127.0.0.1:8000）')
    ap.add_argument('--reset', action='store_true', help='启动前清空历史')
    ap.add_argument('--parity', type=int, default=int(os.environ.get('PIG_PARITY') or 0),
                    help='当前母猪胎次（也可用环境变量 PIG_PARITY 配置；不配置默认 0，前端显示「—」）')
    ap.add_argument('--ear-tag', default=os.environ.get('PIG_EAR_TAG') or '待写入',
                    help='当前母猪耳标号（也可用环境变量 PIG_EAR_TAG 配置；未配置时显示「待写入」）')
    ap.add_argument('--no-auth', action='store_true',
                    help='关闭登录鉴权（只给本机调试用，别在公网/猪场现场用）')
    ap.add_argument('--set-password', default='', metavar='新密码',
                    help='改登录密码后退出，例如 python server/pigapi.py --set-password abc12345')
    ap.add_argument('--ingest-key', default=os.environ.get('PIG_INGEST_KEY') or '',
                    help='给流水线用的写入口令；配了之后 /api/ingest 必须带 X-Ingest-Key')
    ap.add_argument('--verbose', action='store_true')
    args = ap.parse_args()

    data_dir = Path(args.data_dir)
    if args.reset and (data_dir / 'state.json').exists():
        (data_dir / 'state.json').unlink()
        print('[pigapi] 已清空历史数据')

    latest = Path(args.latest_image) if args.latest_image else None
    if latest is None:
        for cand in (Path.home() / 'qwen3vl/outputs/live/latest.jpg',
                     Path('D:/qwen/qwen3vl/outputs/live/latest.jpg')):
            if cand.is_file():
                latest = cand
                break

    frames = Path(args.frames_dir) if args.frames_dir else None
    if frames is None:
        for cand in (Path.home() / 'qwen3vl/outputs/live/images',
                     Path('D:/qwen/qwen3vl/outputs/live/images')):
            if cand.is_dir():
                frames = cand
                break

    # outputs 根目录：先看显式参数，再看 frames 的上两级（outputs/live/images → outputs）
    outputs = Path(args.outputs_dir) if args.outputs_dir else None
    if outputs is None and frames is not None:
        cand = frames.parent.parent
        if cand.is_dir():
            outputs = cand
    if outputs is None:
        for cand in (Path.home() / 'qwen3vl/outputs', Path('D:/qwen/qwen3vl/outputs')):
            if cand.is_dir():
                outputs = cand
                break

    Handler.store = Store(data_dir, latest, frames,
                          parity=args.parity, ear_tag=args.ear_tag,
                          outputs_dir=outputs, vl_api=args.vl_api)
    RECORDER.ensure(Handler.store)
    Handler.verbose = args.verbose
    Handler.ingest_key = args.ingest_key

    auth = Auth(data_dir, enabled=not args.no_auth)
    Handler.store.auth = auth

    if args.set_password:
        if len(args.set_password) < 6:
            print('[pigapi] 密码至少 6 位，没有修改', flush=True)
            return
        auth.set_password(DEFAULT_USER, args.set_password)
        print(f'[pigapi] 已修改 {DEFAULT_USER} 的密码（保存在 {auth.path}）', flush=True)
        return

    srv = ThreadingHTTPServer((args.host, args.port), Handler)
    print(f'[pigapi] 监听 http://{args.host}:{args.port}', flush=True)
    print(f'[pigapi] 数据目录 {data_dir}', flush=True)
    print(f'[pigapi] 最新帧   {latest or "（未配置）"}', flush=True)
    print(f'[pigapi] 产物目录 {outputs or "（未找到，数据集/模型页会显示为空）"}', flush=True)
    print(f'[pigapi] 推理服务 {args.vl_api}', flush=True)
    if auth.enabled:
        print(f'[pigapi] 登录鉴权 已开启 · 账号 {auth.data["user"]}', flush=True)
        if auth._created:
            print(f'[pigapi] 首次启动，密码 {DEFAULT_PASS}（用 --set-password 尽快改掉）', flush=True)
        elif auth.from_env:
            print('[pigapi] 密码已按环境变量 PIG_PW 更新', flush=True)
    else:
        print('[pigapi] 登录鉴权 已关闭（--no-auth）——接口对所有能连到本端口的人开放', flush=True)
    print(f'[pigapi] 把流水线指过来：--push-url http://<本机IP>:{args.port}/api/ingest', flush=True)
    rec_dir = data_dir.parent / 'recordings'
    if RECORD_ENABLED:
        print(f'[pigapi] 录像录制 已开启 · 每 {RECORD_SEG_S} 秒一段 → {rec_dir}（PIG_RECORD=0 可关）', flush=True)
    else:
        print('[pigapi] 录像录制 已关闭（PIG_RECORD=0）', flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print('\n[pigapi] 退出', flush=True)
    finally:
        RECORDER.stop()
        srv.server_close()


if __name__ == '__main__':
    main()
