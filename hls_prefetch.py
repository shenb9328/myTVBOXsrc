#!/usr/bin/env python3
import os, re, ssl, time, threading, urllib.request, urllib.parse
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from http.server import HTTPServer, BaseHTTPRequestHandler
from socketserver import ThreadingMixIn

CACHE_MAX_BYTES = 256 * 1024 * 1024  # 256MB pure RAM cache, 0 disk I/O
PREFETCH_COUNT = 12                  # prefetch next 12 segments
WORKERS = 6                          # 6 concurrent download threads
RETRIES = 3                          # auto retry on transient packet loss

ssl_ctx = ssl.create_default_context()
ssl_ctx.check_hostname = False
ssl_ctx.verify_mode = ssl.CERT_NONE

class RamLRUCache:
    def __init__(self, max_bytes):
        self.max_bytes = max_bytes
        self.cur_bytes = 0
        self.data = OrderedDict()
        self.inflight = {}
        self.lock = threading.Lock()

    def get(self, key):
        with self.lock:
            val = self.data.get(key)
            if val is not None:
                self.data.move_to_end(key)
            return val

    def put(self, key, content, content_type):
        size = len(content)
        with self.lock:
            if key in self.data:
                self.cur_bytes -= len(self.data[key][0])
                del self.data[key]
            self.data[key] = (content, content_type, time.time())
            self.cur_bytes += size
            while self.cur_bytes > self.max_bytes and self.data:
                _, (old_c, _, _) = self.data.popitem(last=False)
                self.cur_bytes -= len(old_c)

cache = RamLRUCache(CACHE_MAX_BYTES)
playlist_segments = {}
executor = ThreadPoolExecutor(max_workers=WORKERS)

def fetch_url(url, timeout=10):
    last_err = None
    for attempt in range(RETRIES):
        try:
            opener = urllib.request.build_opener(urllib.request.HTTPSHandler(context=ssl_ctx))
            req = urllib.request.Request(url, headers={
                'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36',
                'Accept': '*/*'
            })
            with opener.open(req, timeout=timeout) as resp:
                return resp.read(), resp.headers.get('Content-Type', 'application/octet-stream'), resp.geturl()
        except Exception as e:
            last_err = e
            time.sleep(0.3 * (attempt + 1))
    raise last_err

def ensure_cached(url):
    hit = cache.get(url)
    if hit is not None:
        return hit[0], hit[1]
    with cache.lock:
        ev = cache.inflight.get(url)
        if ev is None:
            ev = threading.Event()
            cache.inflight[url] = ev
            owner = True
        else:
            owner = False
    if not owner:
        ev.wait(timeout=20)
        hit = cache.get(url)
        if hit is not None:
            return hit[0], hit[1]
    try:
        data, ctype, _ = fetch_url(url)
        cache.put(url, data, ctype)
        return data, ctype
    finally:
        with cache.lock:
            e = cache.inflight.pop(url, None)
            if e:
                e.set()

def trigger_prefetch(seg_url):
    info = playlist_segments.get(seg_url)
    if not info:
        return
    segs, idx = info
    for nxt in segs[idx + 1 : idx + 1 + PREFETCH_COUNT]:
        if cache.get(nxt) is None:
            executor.submit(safe_prefetch, nxt)

def safe_prefetch(url):
    try:
        ensure_cached(url)
    except Exception:
        pass

class ThreadedHTTPServer(ThreadingMixIn, HTTPServer):
    daemon_threads = True

class HLSProxyHandler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        pass

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header('Access-Control-Allow-Origin', '*')
        self.send_header('Access-Control-Allow-Methods', 'GET, OPTIONS')
        self.send_header('Access-Control-Allow-Headers', '*')
        self.end_headers()

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        qs = urllib.parse.parse_qs(parsed.query)
        if parsed.path == '/status':
            body = f'RAM Cache: {cache.cur_bytes/1024/1024:.1f} MB / {CACHE_MAX_BYTES/1024/1024:.0f} MB | Items: {len(cache.data)} | Mode: direct\n'.encode()
            self.send_response(200)
            self.send_header('Content-Type', 'text/plain; charset=utf-8')
            self.send_header('Access-Control-Allow-Origin', '*')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

        target = qs.get('url', [''])[0]
        if not target:
            self.send_error(400, 'Missing url')
            return

        try:
            if parsed.path == '/m3u8':
                raw, _, final_url = fetch_url(target)
                text = raw.decode('utf-8', errors='ignore')
                out_lines = []
                seg_urls = []
                for line in text.splitlines():
                    s = line.strip()
                    if not s:
                        continue
                    if s.startswith('#'):
                        if 'URI="' in s:
                            def repl(m):
                                abs_u = urllib.parse.urljoin(final_url, m.group(1))
                                return f'URI="/seg?url={urllib.parse.quote(abs_u, safe="")}"'
                            s = re.sub(r'URI="([^"]+)"', repl, s)
                        out_lines.append(s)
                    else:
                        abs_u = urllib.parse.urljoin(final_url, s)
                        if '.m3u8' in abs_u.lower():
                            out_lines.append(f'/m3u8?url={urllib.parse.quote(abs_u, safe="")}')
                        else:
                            seg_urls.append(abs_u)
                            out_lines.append(f'/seg?url={urllib.parse.quote(abs_u, safe="")}')
                for i, u in enumerate(seg_urls):
                    playlist_segments[u] = (seg_urls, i)
                for u in seg_urls[:PREFETCH_COUNT]:
                    if cache.get(u) is None:
                        executor.submit(safe_prefetch, u)
                body = ('\n'.join(out_lines) + '\n').encode('utf-8')
                self.send_response(200)
                self.send_header('Content-Type', 'application/vnd.apple.mpegurl')
                self.send_header('Access-Control-Allow-Origin', '*')
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            elif parsed.path == '/seg':
                trigger_prefetch(target)
                data, ctype = ensure_cached(target)
                self.send_response(200)
                self.send_header('Content-Type', ctype)
                self.send_header('Access-Control-Allow-Origin', '*')
                self.send_header('Content-Length', str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            else:
                self.send_error(404)
        except Exception as e:
            self.send_error(502, str(e))

if __name__ == '__main__':
    port = int(os.environ.get('HLS_PORT', '5889'))
    print(f'HLS RAM Prefetch Proxy listening on 0.0.0.0:{port} (direct, cache={CACHE_MAX_BYTES//1024//1024}MB, workers={WORKERS})', flush=True)
    ThreadedHTTPServer(('0.0.0.0', port), HLSProxyHandler).serve_forever()
