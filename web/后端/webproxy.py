#!/usr/bin/env python3
"""静态站 + /api 反向代理（单文件、纯标准库、零依赖）。

真机上不想装 nginx 时用这个：一个进程同时提供
  - 前端构建产物 dist（8080 端口）
  - /api/* 转发到本机 pigapi（8081）
这样浏览器看到的永远是同源地址，没有 CORS，也不用改前端代码。

用法：
  python3 server/webproxy.py --port 8080 --root dist --api http://127.0.0.1:8081
  python3 server/webproxy.py --help
"""
from __future__ import annotations

import argparse
import http.client
import mimetypes
import os
import socket
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote, urlparse

mimetypes.add_type('application/javascript', '.js')
mimetypes.add_type('text/css', '.css')
mimetypes.add_type('image/svg+xml', '.svg')
mimetypes.add_type('font/woff2', '.woff2')

# 这些路径必须实时，绝不能被浏览器或代理缓存
NO_STORE = ('/api/live/latest.jpg', '/api/live/status', '/api/live/stream',
            '/api/dashboard', '/api/farrowing', '/api/alerts', '/index.html')


class Handler(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'
    root: Path = Path('dist')
    api_host = '127.0.0.1'
    api_port = 8081
    verbose = False

    # ---------------------------------------------------------------- 通用
    def log_message(self, fmt, *args):  # noqa: A003
        if self.verbose:
            sys.stderr.write('%s - %s\n' % (self.address_string(), fmt % args))

    def _send(self, code: int, body: bytes, ctype: str, cache: str) -> None:
        self.send_response(code)
        self.send_header('Content-Type', ctype)
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', cache)
        if ctype.startswith('image/') or ctype == 'application/json':
            self.send_header('Access-Control-Allow-Origin', '*')
        self.end_headers()
        if self.command != 'HEAD':
            self.wfile.write(body)

    def _json(self, code: int, text: str) -> None:
        self._send(code, text.encode('utf-8'), 'application/json; charset=utf-8', 'no-store')

    # ---------------------------------------------------------------- 代理
    def _pipe_stream(self, resp, conn, ctype: str) -> None:
        """MJPEG 这类长连接不能 resp.read() 到底。

        注：原来一律 read() 完再转发，对普通接口没问题，但对推流会一直黑屏——
        因为那条连接永远不会结束。这里改成逐块透传，谁先断就关谁。
        """
        self.close_connection = True
        try:
            # 同 pigapi：限制内核发送缓冲，避免慢客户端把视频帧攒出十几秒延迟
            self.connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            self.connection.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 32768)
        except OSError:
            pass
        try:
            self.send_response(resp.status)
            self.send_header('Content-Type', ctype)
            self.send_header('Cache-Control', 'no-store, no-cache, must-revalidate')
            self.send_header('Connection', 'close')
            self.send_header('Access-Control-Allow-Origin', '*')
            self.end_headers()
            while True:
                chunk = resp.read(8192)
                if not chunk:
                    break
                self.wfile.write(chunk)
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass                        # 关页面 / 切网 / 上游断开，都是正常结束
        finally:
            try:
                conn.close()
            except OSError:
                pass

    def _pipe_range(self, resp, conn, ctype: str) -> None:
        """录像这类大文件：状态码和 Range 头原样透传，按块转发。

        以前整段 resp.read() 再 _send()，会把后端的 206 改回 200，还丢掉
        Content-Range / Accept-Ranges —— 浏览器以为服务器不支持分段，
        进度条拖不动；几个 GB 的 mp4 还会整个读进内存。这里修掉。
        """
        try:
            self.send_response(resp.status)
            self.send_header('Content-Type', ctype)
            for k in ('Content-Length', 'Content-Range', 'Accept-Ranges'):
                v = resp.getheader(k)
                if v:
                    self.send_header(k, v)
            self.send_header('Cache-Control', 'no-cache')
            self.end_headers()
            if self.command != 'HEAD':
                while True:
                    chunk = resp.read(65536)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass                        # 关页面 / 拖动进度条会主动断掉旧连接，属正常
        finally:
            try:
                conn.close()
            except OSError:
                pass

    def _proxy(self) -> bool:
        """把 /api 开头的请求原样转给 pigapi，返回 True 表示已处理。"""
        if not self.path.startswith('/api'):
            return False
        length = int(self.headers.get('Content-Length') or 0)
        body = self.rfile.read(length) if length else None
        try:
            conn = http.client.HTTPConnection(self.api_host, self.api_port, timeout=15)
            headers = {k: v for k, v in self.headers.items()
                       if k.lower() not in ('host', 'connection', 'accept-encoding')}
            conn.request(self.command, self.path, body=body, headers=headers)
            resp = conn.getresponse()
            ctype = resp.getheader('Content-Type') or 'application/octet-stream'
            if ctype.startswith('multipart/') or 'x-mixed-replace' in ctype:
                self._pipe_stream(resp, conn, ctype)
                return True
            if self.path.startswith('/api/recording/'):
                self._pipe_range(resp, conn, ctype)
                return True
            data = resp.read()
            conn.close()
        except (ConnectionRefusedError, OSError) as e:
            # 后端没起：返回 503，前端会自动回落到 demo 数据
            self._json(503, '{"error":"pigapi 不可用","detail":"%s"}' % str(e).replace('"', "'"))
            return True
        cache = 'no-store' if self.path.startswith(NO_STORE) or body else 'no-cache'
        self._send(resp.status, data, ctype, cache)
        return True

    # ---------------------------------------------------------------- 静态
    def _static(self) -> None:
        rel = unquote(urlparse(self.path).path).lstrip('/') or 'index.html'
        target = (self.root / rel).resolve()
        try:
            target.relative_to(self.root.resolve())
        except ValueError:                      # ../ 越界，直接拒绝
            self._json(403, '{"error":"forbidden"}')
            return

        if target.is_dir():
            target = target / 'index.html'
        if not target.is_file():
            # hash 路由本身不需要回退，但静态资源 404 时回首页比白屏友好
            target = self.root / 'index.html'
            if not target.is_file():
                self._json(404, '{"error":"dist 不存在，先 npm run build"}')
                return

        try:
            data = target.read_bytes()
        except OSError as e:
            self._json(500, '{"error":"%s"}' % e)
            return
        ctype = mimetypes.guess_type(str(target))[0] or 'application/octet-stream'
        if ctype.startswith('text/') or ctype in ('application/javascript', 'application/json'):
            ctype += '; charset=utf-8'
        rel_name = '/' + str(target.relative_to(self.root.resolve())).replace(os.sep, '/')
        if rel_name in NO_STORE:
            cache = 'no-store'
        elif rel_name.startswith('/assets/'):
            cache = 'no-cache'   # 改为每次校验：直接改 dist 内容后强刷即生效
        else:
            cache = 'no-cache'
        self._send(200, data, ctype, cache)

    # ---------------------------------------------------------------- 动词
    def do_GET(self):  # noqa: N802
        if not self._proxy():
            self._static()

    def do_HEAD(self):  # noqa: N802
        if not self._proxy():
            self._static()

    def do_POST(self):  # noqa: N802
        if not self._proxy():
            self._json(404, '{"error":"not found","path":"%s"}' % self.path)


def main() -> None:
    ap = argparse.ArgumentParser(description='静态站 + /api 反代')
    ap.add_argument('--host', default='0.0.0.0')
    ap.add_argument('--port', type=int, default=8080)
    ap.add_argument('--root', default='dist', help='前端构建产物目录')
    ap.add_argument('--api', default='http://127.0.0.1:8081', help='pigapi 地址')
    ap.add_argument('--verbose', action='store_true')
    args = ap.parse_args()

    root = Path(args.root).resolve()
    if not (root / 'index.html').is_file():
        print(f'[web] 警告：{root}/index.html 不存在，先执行 npm run build', flush=True)

    u = urlparse(args.api)
    Handler.root = root
    Handler.api_host = u.hostname or '127.0.0.1'
    Handler.api_port = u.port or 8081
    Handler.verbose = args.verbose

    srv = ThreadingHTTPServer((args.host, args.port), Handler)
    srv.daemon_threads = True
    print(f'[web] http://{args.host}:{args.port}  root={root}', flush=True)
    print(f'[web] /api -> http://{Handler.api_host}:{Handler.api_port}', flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print('\n[web] 退出', flush=True)


if __name__ == '__main__':
    main()
