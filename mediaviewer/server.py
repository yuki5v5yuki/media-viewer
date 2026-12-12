"""メディアビューア本体（ローカル専用の小さなサーバー）。

- 127.0.0.1 だけで待ち受ける。外へは何も送らない
- 元のフォルダは読むだけ（動かす・名前を変える・消すことはしない）
- 縮小画像のキャッシュ: ~/Library/Caches/media-viewer/
- どこまで見たか等の記録: ~/Library/Application Support/media-viewer/state.json

使い方:  python3 server.py [フォルダ]
  すでに動いていればそのサーバーでブラウザを開くだけ。動いていなければ裏で起動する。
  Media Viewer.app（Swift のネイティブアプリ）は `--serve --parent <PID>` で子として起動する。

複数の作品（フォルダ）を同時に開ける。画面側は ?root=<フォルダ> で作品を指定し、
API にも root を付けて送る（窓ごとに別の作品・別の続き位置）。
"""
from __future__ import annotations

import hashlib
import json
import mimetypes
import os
import re
import struct
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from mediaviewer.natsort import file_key, folder_key  # noqa: E402

HOST = "127.0.0.1"
PREFERRED_PORT = 47913
IDLE_EXIT_SEC = 3 * 60 * 60  # 3時間だれも見ていなければ自動で終わる（ブラウザで使うとき）
API_VERSION = 2  # 2: 複数の作品を同時に開ける（?root=）
MAX_LIBS = 24     # 同時に覚えておく作品の数（古いものから忘れる。また開けば読み直す）

HOME = os.path.expanduser("~")
CACHE_DIR = os.path.join(HOME, "Library", "Caches", "media-viewer")
THUMB_DIR = os.path.join(CACHE_DIR, "img")
SUPPORT_DIR = os.path.join(HOME, "Library", "Application Support", "media-viewer")
STATE_FILE = os.path.join(SUPPORT_DIR, "state.json")
SERVER_FILE = os.path.join(SUPPORT_DIR, "server.json")
LOG_FILE = os.path.join(HOME, "Library", "Logs", "media-viewer.log")
DIMS_FILE = os.path.join(CACHE_DIR, "dims.json")
STATIC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")

IMAGE_EXT = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".heic", ".avif", ".bmp"}
VIDEO_EXT = {".mp4", ".webm", ".m4v", ".mov"}
SF_DATALESS = 0x40000000  # iCloud の「クラウドだけ」のファイル
ALLOWED_WIDTHS = (240, 800, 1200, 1600, 2400)

mimetypes.add_type("image/webp", ".webp")
mimetypes.add_type("image/avif", ".avif")
mimetypes.add_type("image/heic", ".heic")
mimetypes.add_type("video/webm", ".webm")
mimetypes.add_type("text/javascript", ".js")


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


# ---------------------------------------------------------------- 保存まわり

def _read_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def _write_json(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), suffix=".tmp")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


class State:
    def __init__(self):
        self.lock = threading.Lock()
        self.data = _read_json(STATE_FILE, {})
        self.data.setdefault("roots", {})
        self.data.setdefault("prefs", {})

    def save(self):
        with self.lock:
            _write_json(STATE_FILE, self.data)

    def root(self, root):
        with self.lock:
            return dict(self.data["roots"].get(root, {}))

    def update_root(self, root, **kw):
        with self.lock:
            r = self.data["roots"].setdefault(root, {})
            r.update(kw)
            r["updated"] = time.time()
            self.data["last_root"] = root
        self.save()

    def recent(self):
        with self.lock:
            items = sorted(self.data["roots"].items(), key=lambda kv: -kv[1].get("updated", 0))
        return [{"root": k, "updated": v.get("updated", 0), "index": v.get("index", 0),
                 "total": v.get("total", 0)} for k, v in items if os.path.isdir(k)][:12]


# ---------------------------------------------------------------- 画像サイズ

def _image_size(path):
    """ヘッダーだけ読んで (幅, 高さ) を返す。分からなければ None。"""
    try:
        with open(path, "rb") as f:
            head = f.read(32)
            if head[:8] == b"\x89PNG\r\n\x1a\n":
                return struct.unpack(">II", head[16:24])
            if head[:6] in (b"GIF87a", b"GIF89a"):
                return struct.unpack("<HH", head[6:10])
            if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
                f.seek(12)
                chunk = f.read(30)
                kind = chunk[:4]
                if kind == b"VP8X":
                    w = int.from_bytes(chunk[12:15], "little") + 1
                    h = int.from_bytes(chunk[15:18], "little") + 1
                    return w, h
                if kind == b"VP8 ":
                    w, h = struct.unpack("<HH", chunk[14:18])
                    return w & 0x3FFF, h & 0x3FFF
                if kind == b"VP8L":
                    b = chunk[9:13]
                    w = 1 + (((b[1] & 0x3F) << 8) | b[0])
                    h = 1 + (((b[3] & 0xF) << 10) | (b[2] << 2) | ((b[1] & 0xC0) >> 6))
                    return w, h
                return None
            if head[:2] == b"\xff\xd8":
                f.seek(2)
                while True:
                    b = f.read(1)
                    while b and b != b"\xff":
                        b = f.read(1)
                    while b == b"\xff":
                        b = f.read(1)
                    if not b:
                        return None
                    marker = b[0]
                    if marker in (0xD8, 0x01) or 0xD0 <= marker <= 0xD7:
                        continue
                    seg = f.read(2)
                    if len(seg) < 2:
                        return None
                    ln = struct.unpack(">H", seg)[0]
                    if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7,
                                  0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
                        data = f.read(5)
                        h, w = struct.unpack(">HH", data[1:5])
                        return w, h
                    f.seek(ln - 2, 1)
    except Exception:
        return None
    return None


def is_cloud_only(path):
    """iCloud で未ダウンロードなら True（stat は中身を落とさない）。"""
    try:
        st = os.stat(path)
    except FileNotFoundError:
        return True
    except OSError:
        return False
    return bool(getattr(st, "st_flags", 0) & SF_DATALESS)


# ---------------------------------------------------------------- 一覧づくり

class Library:
    """ルート以下を自然順で1本に並べたもの。"""

    def __init__(self, root, order=None):
        self.root = root
        self.paths = []      # 通し番号 -> 実ファイル
        self.chapters = []
        self._scan(order or [])

    def _scan(self, order):
        dims_cache = _read_json(DIMS_FILE, {})
        raw = []  # (rel, [(name, abspath, realname)])

        def walk(d, rel):
            try:
                entries = list(os.scandir(d))
            except OSError:
                return
            files, dirs = [], []
            for e in entries:
                name = e.name
                real = name
                m = re.match(r"^\.(.+)\.icloud$", name)
                if m:  # 古い macOS の未ダウンロード表示
                    real = m.group(1)
                elif name.startswith("."):
                    continue
                try:
                    if e.is_dir(follow_symlinks=False):
                        if not m:
                            dirs.append(e)
                        continue
                except OSError:
                    continue
                ext = os.path.splitext(real)[1].lower()
                if ext in IMAGE_EXT or ext in VIDEO_EXT:
                    files.append((real, os.path.join(d, real)))
            if files:
                files.sort(key=lambda x: file_key(x[0]))
                raw.append((rel, files))
            dirs.sort(key=lambda e: folder_key(e.name))
            for e in dirs:
                walk(e.path, os.path.join(rel, e.name) if rel else e.name)

        walk(self.root, "")

        if order:  # 手で並べ替えた順を優先。新しく増えたフォルダは後ろへ
            pos = {p: i for i, p in enumerate(order)}
            raw = sorted(enumerate(raw), key=lambda t: (pos.get(t[1][0], len(pos) + t[0])))
            raw = [r for _, r in raw]

        # サイズを（キャッシュに無いものだけ）並列で読む
        todo = []
        stats = {}
        for _, files in raw:
            for _, p in files:
                try:
                    st = os.stat(p)
                    stats[p] = st
                except OSError:
                    stats[p] = None
                    continue
                if os.path.splitext(p)[1].lower() in VIDEO_EXT:
                    continue
                c = dims_cache.get(p)
                if c and c[0] == st.st_size and c[1] == st.st_mtime_ns:
                    continue
                if st.st_flags & SF_DATALESS:
                    continue
                todo.append(p)
        if todo:
            with ThreadPoolExecutor(8) as ex:
                for p, wh in zip(todo, ex.map(_image_size, todo)):
                    if wh:
                        st = stats[p]
                        dims_cache[p] = [st.st_size, st.st_mtime_ns, wh[0], wh[1]]
            _write_json(DIMS_FILE, dims_cache)

        sig = hashlib.sha1(self.root.encode())
        for rel, files in raw:
            items = []
            for name, p in files:
                st = stats.get(p)
                cloud = st is None or bool(st.st_flags & SF_DATALESS)
                kind = "video" if os.path.splitext(name)[1].lower() in VIDEO_EXT else "image"
                w = h = 0
                c = dims_cache.get(p)
                if c and st and c[0] == st.st_size and c[1] == st.st_mtime_ns:
                    w, h = c[2], c[3]
                items.append([len(self.paths), name, kind, w, h, 1 if cloud else 0])
                self.paths.append(p)
                sig.update(f"{p}\0{st.st_size if st else 0}\0{st.st_mtime_ns if st else 0}\n".encode())
            title = rel or os.path.basename(self.root.rstrip("/"))
            self.chapters.append({
                "path": rel, "title": title, "name": os.path.basename(rel) or title,
                "depth": rel.count(os.sep), "items": items,
            })
        self.gen = sig.hexdigest()[:12]

    def to_json(self):
        return {"root": self.root, "gen": self.gen, "total": len(self.paths),
                "chapters": self.chapters}


# ---------------------------------------------------------------- iCloud / 縮小

_dl_lock = threading.Lock()
_dl_started = {}  # path -> time


def request_download(path):
    with _dl_lock:
        t = _dl_started.get(path)
        if t and time.time() - t < 60:
            return
        _dl_started[path] = time.time()
    try:
        subprocess.Popen(["/usr/bin/brctl", "download", path],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception as e:  # brctl が無い環境では諦める（表示は「未ダウンロード」のまま）
        log("brctl failed", e)


_resize_sema = threading.Semaphore(3)
_resize_locks = {}
_resize_locks_lock = threading.Lock()


def resized_path(src, width):
    """縮小版（JPEG）を作って返す。縮小不要なら None（元画像を返す）。"""
    ext = os.path.splitext(src)[1].lower()
    if ext == ".gif":
        return None  # アニメーションを残す
    st = os.stat(src)
    key = hashlib.sha1(f"{src}\0{st.st_size}\0{st.st_mtime_ns}\0{width}".encode()).hexdigest()
    out = os.path.join(THUMB_DIR, key[:2], key + ".jpg")
    if os.path.exists(out):
        return out
    if ext in (".jpg", ".jpeg", ".png", ".webp"):
        wh = _image_size(src)
        if wh and wh[0] <= width * 1.15:
            return None
    with _resize_locks_lock:
        lk = _resize_locks.setdefault(out, threading.Lock())
    with lk, _resize_sema:
        if os.path.exists(out):
            return out
        os.makedirs(os.path.dirname(out), exist_ok=True)
        tmp = out + f".{os.getpid()}.{threading.get_ident()}.tmp.jpg"
        r = subprocess.run(
            ["/usr/bin/sips", "-s", "format", "jpeg", "-s", "formatOptions", "82",
             "--resampleWidth", str(width), src, "--out", tmp],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=120)
        if r.returncode != 0 or not os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass
            return None
        os.replace(tmp, out)
    return out


# ---------------------------------------------------------------- サーバー

def norm_root(root):
    return os.path.realpath(os.path.expanduser(root))


class App:
    """読み込んだ作品（Library）を root ごとに持つ。窓ごとに別の作品を見られる。"""

    def __init__(self):
        self.state = State()
        self.libs = {}       # root -> Library（新しく使ったものほど後ろ）
        self.lib_lock = threading.Lock()
        self.scan_locks = {}
        self.last_seen = time.time()
        self.idle_exit = True
        self.port = None

    def open_root(self, root, rescan=True):
        """読み込む（rescan=False なら読み込み済みのものを使う）。"""
        root = norm_root(root)
        if not os.path.isdir(root):
            raise FileNotFoundError(root)
        with self.lib_lock:
            lk = self.scan_locks.setdefault(root, threading.Lock())
        with lk:  # 同じ作品を同時に2回読まない
            if not rescan:
                lib = self.get(root)
                if lib:
                    self.state.update_root(root)
                    return lib
            order = self.state.root(root).get("order")
            t = time.time()
            lib = Library(root, order)
            log(f"scan {root}: {len(lib.paths)} files, {len(lib.chapters)} folders, {time.time() - t:.2f}s")
            with self.lib_lock:
                self.libs.pop(root, None)
                self.libs[root] = lib
                while len(self.libs) > MAX_LIBS:
                    self.libs.pop(next(iter(self.libs)))
        self.state.update_root(root, total=len(lib.paths))
        return lib

    def get(self, root):
        if not root:
            return None
        root = norm_root(root)
        with self.lib_lock:
            lib = self.libs.pop(root, None)
            if lib:
                self.libs[root] = lib  # 使った順に並べ直す
            return lib

    def by_gen(self, gen):
        with self.lib_lock:
            for lib in self.libs.values():
                if lib.gen == gen:
                    return lib
        return None


APP = App()


class Handler(BaseHTTPRequestHandler):
    server_version = "media-viewer"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        pass

    # --- 共通
    def _host_ok(self):
        host = (self.headers.get("Host") or "").split(":")[0]
        return host in ("127.0.0.1", "localhost")

    def _send(self, code, body=b"", ctype="application/json; charset=utf-8", headers=None):
        if isinstance(body, (dict, list)):
            body = json.dumps(body, ensure_ascii=False).encode()
        elif isinstance(body, str):
            body = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if not n:
            return {}
        return json.loads(self.rfile.read(n) or b"{}")

    def _send_file(self, path, cache="no-cache"):
        ctype = mimetypes.guess_type(path)[0] or "application/octet-stream"
        size = os.path.getsize(path)
        start, end = 0, size - 1
        rng = self.headers.get("Range")
        code = 200
        if rng:
            m = re.match(r"bytes=(\d*)-(\d*)", rng)
            if m:
                if m.group(1):
                    start = int(m.group(1))
                    if m.group(2):
                        end = min(int(m.group(2)), size - 1)
                elif m.group(2):
                    start = max(0, size - int(m.group(2)))
                if start > end:
                    self._send(416, b"", headers={"Content-Range": f"bytes */{size}"})
                    return
                code = 206
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(end - start + 1))
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Cache-Control", cache)
        if code == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.end_headers()
        if self.command == "HEAD":
            return
        with open(path, "rb") as f:
            f.seek(start)
            left = end - start + 1
            try:
                while left > 0:
                    chunk = f.read(min(1 << 20, left))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    left -= len(chunk)
            except (BrokenPipeError, ConnectionResetError):
                pass

    # --- GET
    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        if not self._host_ok():
            return self._send(403, {"error": "forbidden"})
        APP.last_seen = time.time()
        u = urllib.parse.urlsplit(self.path)
        q = urllib.parse.parse_qs(u.query)
        p = u.path
        try:
            if p in ("/", "/index.html"):
                return self._send_file(os.path.join(STATIC_DIR, "index.html"))
            if p.startswith("/static/"):
                name = os.path.basename(p)
                f = os.path.join(STATIC_DIR, name)
                if os.path.isfile(f):
                    return self._send_file(f)
                return self._send(404, {"error": "not found"})
            if p == "/api/ping":
                return self._send(200, {"ok": True, "pid": os.getpid(), "api": API_VERSION,
                                        "app": "media-viewer"})
            if p == "/api/library":
                # ?root= があればその作品。無ければ前回の作品（ブラウザで開いたとき）
                want = q.get("root", [""])[0] or APP.state.data.get("last_root")
                lib, err = None, None
                if want:
                    try:
                        lib = APP.open_root(want, rescan=False)
                    except FileNotFoundError:
                        err = f"フォルダが見つかりません: {want}" if q.get("root") else None
                    except Exception as e:
                        err = f"フォルダを読めませんでした: {e}"
                if lib is None:
                    return self._send(200, {"root": None, "error": err, "recent": APP.state.recent()})
                data = lib.to_json()
                data["state"] = APP.state.root(lib.root)
                data["prefs"] = APP.state.data.get("prefs", {})
                data["recent"] = APP.state.recent()
                return self._send(200, data)
            if p == "/api/recent":
                return self._send(200, {"recent": APP.state.recent()})
            if p == "/api/cloud":
                lib = APP.by_gen(q.get("gen", [""])[0])
                if lib is None:
                    return self._send(409, {"error": "stale"})
                ids = [int(x) for x in q.get("ids", [""])[0].split(",") if x.isdigit()]
                res = {}
                for i in ids:
                    if 0 <= i < len(lib.paths):
                        c = is_cloud_only(lib.paths[i])
                        res[i] = 1 if c else 0
                        if not c:
                            wh = _image_size(lib.paths[i])
                            if wh:
                                res[i] = [0, wh[0], wh[1]]
                return self._send(200, res)
            m = re.match(r"^/media/([0-9a-f]+)/(\d+)$", p)
            if m:
                return self._media(m.group(1), int(m.group(2)), q)
            return self._send(404, {"error": "not found"})
        except Exception as e:
            log("error", self.path, repr(e))
            try:
                self._send(500, {"error": str(e)})
            except Exception:
                pass

    def _media(self, gen, i, q):
        lib = APP.by_gen(gen)
        if lib is None or not (0 <= i < len(lib.paths)):
            return self._send(410, {"error": "stale"})
        path = lib.paths[i]
        if is_cloud_only(path):
            if q.get("dl", ["1"])[0] == "1":
                request_download(path)
            return self._send(202, {"cloud": True}, headers={"Cache-Control": "no-store"})
        w = q.get("w", [""])[0]
        if w.isdigit() and os.path.splitext(path)[1].lower() in IMAGE_EXT:
            want = int(w)
            width = next((a for a in ALLOWED_WIDTHS if a >= want), ALLOWED_WIDTHS[-1])
            out = resized_path(path, width)  # 縮小できなければ元を返す
            if out:
                return self._send_file(out, cache="private, max-age=604800")
        return self._send_file(path, cache="private, max-age=604800")

    # --- POST
    def do_POST(self):
        if not self._host_ok():
            return self._send(403, {"error": "forbidden"})
        # 他のサイトから勝手に叩かれないように（JSON 以外は受けない）
        if not (self.headers.get("Content-Type") or "").startswith("application/json"):
            return self._send(415, {"error": "json only"})
        APP.last_seen = time.time()
        p = urllib.parse.urlsplit(self.path).path
        try:
            body = self._body()
            if p == "/api/open":
                lib = APP.open_root(body["root"])
                return self._send(200, {"ok": True, "root": lib.root})
            if p == "/api/rescan":
                lib = APP.get(body.get("root"))
                if lib:
                    APP.open_root(lib.root)
                return self._send(200, {"ok": True})
            if p == "/api/choose":  # ブラウザで使うとき用（アプリでは窓側で選ぶ）
                cur = body.get("root")
                start = body.get("start") or (cur and os.path.dirname(cur)) or HOME
                try:
                    path = choose_folder(start)
                except ChooseError as e:
                    return self._send(200, {"ok": False, "error": str(e)})
                if not path:
                    return self._send(200, {"ok": False, "cancelled": True})
                lib = APP.open_root(path)
                return self._send(200, {"ok": True, "root": lib.root})
            if p == "/api/state":
                root = body.pop("root", None)
                if root and (APP.get(root) or root in APP.state.data["roots"]):
                    allowed = {k: body[k] for k in ("index", "frac", "mode") if k in body}
                    APP.state.update_root(root, **allowed)
                if "prefs" in body and isinstance(body["prefs"], dict):
                    with APP.state.lock:
                        APP.state.data["prefs"].update(body["prefs"])
                    APP.state.save()
                return self._send(200, {"ok": True})
            if p == "/api/order":
                lib = APP.get(body.get("root"))
                if lib is None:
                    return self._send(400, {"error": "no library"})
                order = body.get("order")
                APP.state.update_root(lib.root, order=order if order else None)
                APP.open_root(lib.root)
                return self._send(200, {"ok": True})
            if p == "/api/reveal":  # Finder で場所を見せる（選択するだけ。何も変更しない）
                lib = APP.get(body.get("root"))
                i = int(body.get("index", -1))
                if lib and 0 <= i < len(lib.paths):
                    subprocess.Popen(["/usr/bin/open", "-R", lib.paths[i]])
                return self._send(200, {"ok": True})
            if p == "/api/quit":
                self._send(200, {"ok": True})
                threading.Thread(target=lambda: (time.sleep(0.3), os._exit(0)), daemon=True).start()
                return
            return self._send(404, {"error": "not found"})
        except FileNotFoundError as e:
            return self._send(404, {"error": f"フォルダが見つかりません: {e}"})
        except Exception as e:
            log("error", self.path, repr(e))
            return self._send(500, {"error": str(e)})


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):
        if isinstance(sys.exc_info()[1], (ConnectionError, TimeoutError)):
            return  # ブラウザが読み込みを途中でやめただけ
        super().handle_error(request, client_address)


class ChooseError(Exception):
    pass


def choose_folder(start):
    """macOS の「フォルダを選ぶ」画面を前面に出す。キャンセルなら None。"""
    if not start or not os.path.isdir(start):
        start = HOME
    start = start.replace("\\", "").replace('"', "")
    script = [
        "-e", "activate",  # osascript 自身を前面へ
        "-e", f'set p to choose folder with prompt "見たいフォルダを選んでください" '
              f'default location (POSIX file "{start}")',
        "-e", "POSIX path of p",
    ]
    try:
        r = subprocess.run(["/usr/bin/osascript", *script], capture_output=True, text=True,
                           timeout=15 * 60)
    except subprocess.TimeoutExpired:
        raise ChooseError("フォルダを選ぶ画面が時間切れになりました。もう一度押してください。")
    if r.returncode == 0 and r.stdout.strip():
        return r.stdout.strip()
    if "-128" in r.stderr:  # キャンセル
        return None
    log("choose folder failed", r.returncode, r.stderr.strip())
    detail = r.stderr.strip()[:120]
    raise ChooseError("フォルダを選ぶ画面を出せませんでした。下の欄にフォルダの場所を貼り付けて「開く」を押してください。"
                      + (f"（{detail}）" if detail else ""))


def _idle_watch():
    while True:
        time.sleep(60)
        if APP.idle_exit and time.time() - APP.last_seen > IDLE_EXIT_SEC:
            log("idle, exit")
            try:
                os.remove(SERVER_FILE)
            except OSError:
                pass
            os._exit(0)


def _parent_watch(ppid):
    """親（Media Viewer.app）がいなくなったら止まる（強制終了された場合の後始末）。"""
    while True:
        time.sleep(2)
        if os.getppid() != ppid:
            log(f"parent {ppid} gone, exit")
            try:
                if _read_json(SERVER_FILE, {}).get("pid") == os.getpid():
                    os.remove(SERVER_FILE)
            except OSError:
                pass
            os._exit(0)


def serve(root=None, parent=None):
    import signal

    def _bye(sig, frame):
        log(f"signal {sig}, exit (ppid={os.getppid()})")
        os._exit(0)
    signal.signal(signal.SIGTERM, _bye)
    os.makedirs(SUPPORT_DIR, exist_ok=True)
    os.makedirs(THUMB_DIR, exist_ok=True)
    httpd = None
    for port in (PREFERRED_PORT, 0):
        try:
            httpd = Server((HOST, port), Handler)
            break
        except OSError:
            continue
    APP.port = httpd.server_address[1]
    if root:
        try:
            APP.open_root(root)
        except Exception as e:
            log("open failed", e)
    _write_json(SERVER_FILE, {"port": APP.port, "pid": os.getpid(), "api": API_VERSION})
    if parent:  # アプリの子: アプリが開いている間は放置でも止まらない
        APP.idle_exit = False
        threading.Thread(target=_parent_watch, args=(parent,), daemon=True).start()
    threading.Thread(target=_idle_watch, daemon=True).start()
    log(f"listening on http://{HOST}:{APP.port}/")
    httpd.serve_forever()


# ---------------------------------------------------------------- 起動役

def _ping(port):
    """今の版のメディアビューアのサーバーなら True。"""
    try:
        with urllib.request.urlopen(f"http://{HOST}:{port}/api/ping", timeout=1.5) as r:
            d = json.load(r)
            return bool(d.get("ok")) and d.get("api", 1) >= API_VERSION
    except Exception:
        return False


def _post(port, path, data):
    req = urllib.request.Request(f"http://{HOST}:{port}{path}", data=json.dumps(data).encode(),
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=120) as r:
        return json.load(r)


def _wait_server(sec=15):
    end = time.time() + sec
    while time.time() < end:
        info = _read_json(SERVER_FILE, {})
        port = info.get("port")
        if port and _ping(port):
            return port
        time.sleep(0.15)
    return None


def launch(root=None, open_browser=True):
    info = _read_json(SERVER_FILE, {})
    port = info.get("port")
    if not (port and _ping(port)):
        try:
            os.remove(SERVER_FILE)
        except OSError:
            pass
        os.makedirs(os.path.dirname(LOG_FILE), exist_ok=True)
        logf = open(LOG_FILE, "a")
        subprocess.Popen([sys.executable, os.path.abspath(__file__), "--serve"],
                         stdout=logf, stderr=logf, stdin=subprocess.DEVNULL,
                         start_new_session=True, cwd=HOME)
        port = _wait_server(15)
        if not port:
            print("サーバーを起動できませんでした。ログ:", LOG_FILE)
            sys.exit(1)
    url = f"http://{HOST}:{port}/"
    if root:
        _post(port, "/api/open", {"root": root})
        url += "?root=" + urllib.parse.quote(norm_root(root))
    print("開きました:", url, file=sys.stderr)
    if open_browser:
        subprocess.run(["/usr/bin/open", url])
    return port


def main(argv):
    if argv and argv[0] == "--serve":
        rest = argv[1:]
        parent = None
        if "--parent" in rest:
            i = rest.index("--parent")
            parent = int(rest[i + 1])
            del rest[i:i + 2]
        serve(rest[0] if rest else None, parent)
        return
    no_browser = "--no-browser" in argv
    argv = [a for a in argv if a != "--no-browser"]
    root = argv[0] if argv else None
    if root and not os.path.isdir(os.path.expanduser(root)):
        print("フォルダが見つかりません:", root)
        sys.exit(1)
    launch(os.path.abspath(os.path.expanduser(root)) if root else None, not no_browser)


if __name__ == "__main__":
    main(sys.argv[1:])
