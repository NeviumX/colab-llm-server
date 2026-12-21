"""Colab VM 上でのモデルの探索・高速取得（Drive API 並列 Range DL / FUSE 並列コピー / HF・URL DL）・LRU 容量整理。

標準ライブラリのみで動作し、コマンドラインからも router_gateway.py からも利用できる。

    python3 model_fetch.py list     --models DIR [--drive-models DIR] --state DIR [options]
    python3 model_fetch.py ensure   --models DIR [--drive-models DIR] --state DIR --spec SPEC [options]
    python3 model_fetch.py download --models DIR [--drive-models DIR] --state DIR --spec SPEC [--to-drive] [options]
"""

import argparse
from concurrent.futures import FIRST_EXCEPTION, ThreadPoolExecutor, wait
import fnmatch
import hashlib
import ipaddress
import json
import os
from pathlib import Path, PurePosixPath
import re
import secrets
import shutil
import signal
import socket
import sys
import threading
import time
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode, urljoin, urlsplit, unquote
import urllib.request

import model_sources

CHUNK = int(os.environ.get("LLM_FETCH_CHUNK_BYTES", str(64 * 1024 * 1024)))
WORKERS_DRIVE_API = int(os.environ.get("LLM_DRIVE_API_WORKERS", "8"))
WORKERS_FUSE = 4
SPARE = int(os.environ.get("LLM_DISK_SPARE_BYTES", str(1024 ** 3)))
HF_BASE = os.environ.get("LLM_HF_BASE", "https://huggingface.co").rstrip("/")
DRIVE_API_BASE = os.environ.get("LLM_DRIVE_API_BASE", "https://www.googleapis.com/drive/v3/files").rstrip("/")
ALLOW_LOCAL_URLS = os.environ.get("LLM_ALLOW_LOCAL_URLS") == "1"

TEXTS = {
    "ja": {
        "bad_url": "https:// で始まる URL、hf:<owner>/<repo>:<quant>、または Drive 上のファイル名を指定してください: {spec}",
        "hf_url": "Hugging Face はファイルページの URL または hf:<owner>/<repo>:<量子化名> を指定してください。",
        "not_https": "HTTPS 以外の接続先にはアクセスできません。",
        "private": "プライベート／内部アドレスには接続できません。",
        "unresolved": "ホスト名を解決できません: {host}",
        "too_many_redirects": "リダイレクト回数が上限を超えました。",
        "http_error": "ダウンロードに失敗しました（HTTP {status}）{hint}",
        "hint_auth": "。認証が必要なモデルの場合は config/config.local.env に HF_TOKEN を設定してください。",
        "not_a_model": "モデルファイルではなく Web ページまたは JSON が返されました。URL または HF_TOKEN を確認してください。",
        "empty": "ダウンロードされたファイルが空です。",
        "size_mismatch": "取得したファイルサイズが一致しません（期待: {expected}、実際: {actual}）。",
        "no_space": "ランタイムのディスク空き容量が不足しています（必要: {need}、空き: {free}）。",
        "direct_fuse": "ディスク空き容量が不足しているため、Google ドライブから直接読み込みます（mmap 無効）: {name}",
        "evicted": "ディスク空き容量を確保するため、VM 上の古いモデルキャッシュを削除しました: {name}（{size}）",
        "no_drive_token": "Drive API の認証情報がありません。",
        "drive_not_found": "Google ドライブ上にファイルが見つかりません: {name}",
        "range_unsupported": "範囲指定リクエスト（Range）が拒否されました。",
        "not_found": "指定されたモデルが見つかりません: {spec}",
        "hf_no_match": "Hugging Face リポジトリ {repo} に条件 '{pattern}' に一致する GGUF が見つかりません。",
        "hf_no_mmproj": "Hugging Face リポジトリ {repo} に mmproj GGUF が見つかりません。",
        "hf_ambiguous": "Hugging Face リポジトリ {repo} に複数の量子化モデルが一致しました。より具体的に指定してください: {choices}",
        "no_drive_mount": "Google ドライブがマウントされていないため、ドライブへの保存はできません。",
        "downloading_url": "URL からダウンロード中",
        "downloading_drive_api": "Drive API で並列ダウンロード中",
        "copying_drive": "Google ドライブからコピー中",
        "copying_to_drive": "Google ドライブへ保存中",
        "saved_runtime": "ランタイムに配置しました: {path}",
        "saved_drive": "ランタイムと Google ドライブに保存しました: {path}",
        "cancelled": "モデルの取得を中止しました。",
    },
    "en": {
        "bad_url": "Specify an https:// URL, hf:<owner>/<repo>:<quant>, or a model filename on Drive: {spec}",
        "hf_url": "For Hugging Face, specify a file URL or hf:<owner>/<repo>:<quant>.",
        "not_https": "Refusing to connect to a non-HTTPS URL.",
        "private": "Refusing to connect to a private or internal address.",
        "unresolved": "Could not resolve hostname: {host}",
        "too_many_redirects": "Too many redirects.",
        "http_error": "Download failed (HTTP {status}){hint}",
        "hint_auth": ". If the model requires authentication, set HF_TOKEN in config/config.local.env.",
        "not_a_model": "Received a web page or JSON instead of a model file. Check the URL or HF_TOKEN.",
        "empty": "Downloaded file is empty.",
        "size_mismatch": "Downloaded file size mismatch (expected: {expected}, actual: {actual}).",
        "no_space": "Not enough free disk space on runtime (needed: {need}, free: {free}).",
        "direct_fuse": "Insufficient local disk space; falling back to reading directly from Google Drive (mmap=0): {name}",
        "evicted": "Removed old cached model from VM local disk to free space: {name} ({size})",
        "no_drive_token": "No Drive API credentials available.",
        "drive_not_found": "File not found on Google Drive: {name}",
        "range_unsupported": "Server did not honor HTTP Range request.",
        "not_found": "Model not found: {spec}",
        "hf_no_match": "No GGUF matching '{pattern}' found in Hugging Face repo {repo}.",
        "hf_no_mmproj": "No mmproj GGUF found in Hugging Face repo {repo}.",
        "hf_ambiguous": "Multiple GGUF models matched in {repo}; specify more precisely: {choices}",
        "no_drive_mount": "Google Drive is not mounted; cannot save to Drive.",
        "downloading_url": "Downloading from URL",
        "downloading_drive_api": "Downloading via Drive API (parallel)",
        "copying_drive": "Copying from Google Drive",
        "copying_to_drive": "Copying to Google Drive",
        "saved_runtime": "Staged on runtime: {path}",
        "saved_drive": "Saved to runtime and Google Drive: {path}",
        "cancelled": "Model download cancelled.",
    },
}


def t(key, **values):
    lang = "ja" if os.environ.get("MSG_LANG") == "ja" else "en"
    return TEXTS[lang][key].format(**values)


class Failure(Exception):
    """利用者に見せる理由のある失敗。"""


class Stopped(Exception):
    """シグナル等による中断。"""


class Progress:
    """1 行の進捗バーを標準出力に書く。SSH 越しでも順序が乱れないよう標準出力に統一する。"""

    def __init__(self, enabled=True):
        self.enabled = enabled
        self.lock = threading.Lock()
        self.started = self.last = time.monotonic()
        self.label, self.done, self.total = "", 0, 0
        self.open = False

    def start(self, label, total):
        with self.lock:
            self._end_locked()
            self.label, self.done, self.total = label, 0, int(total or 0)
            self.started = self.last = time.monotonic()
            self._draw_locked()

    def advance(self, amount):
        with self.lock:
            self.done += amount
            now = time.monotonic()
            if now - self.last >= 0.5:
                self.last = now
                self._draw_locked()

    def end_line(self):
        with self.lock:
            self._end_locked()

    def _draw_locked(self):
        if not self.enabled:
            return
        speed = self.done / max(time.monotonic() - self.started, 0.001)
        if self.total > 0:
            ratio = min(1.0, self.done / self.total)
            filled = int(28 * ratio)
            line = (f"{self.label} [{'#' * filled}{'.' * (28 - filled)}] {ratio * 100:5.1f}% "
                    f"{model_sources.size_text(self.done)} / {model_sources.size_text(self.total)} "
                    f"{model_sources.size_text(speed)}/s")
        else:
            line = f"{self.label} {model_sources.size_text(self.done)} {model_sources.size_text(speed)}/s"
        sys.stdout.write("\r" + line + " " * 4)
        sys.stdout.flush()
        self.open = True

    def _end_locked(self):
        if self.open:
            self._draw_locked()
            sys.stdout.write("\n")
            sys.stdout.flush()
            self.open = False


def write_all(fd, data):
    view = memoryview(data)
    while view:
        view = view[os.write(fd, view):]


def parallel_fill(fd, total, read_range, progress, interrupted, workers):
    stop = threading.Event()
    if total > 0:
        os.ftruncate(fd, total)

    def one(start):
        end = min(start + CHUNK, total)
        pos = start
        for block in read_range(start, end):
            if stop.is_set() or interrupted():
                stop.set()
                raise Stopped()
            if pos + len(block) > end:
                raise Failure(t("size_mismatch", expected=end - start, actual=pos + len(block) - start))
            os.pwrite(fd, block, pos)
            pos += len(block)
            progress.advance(len(block))
        if pos != end:
            raise Failure(t("size_mismatch", expected=end - start, actual=pos - start))

    if total == 0:
        raise Failure(t("empty"))

    with ThreadPoolExecutor(max_workers=workers) as pool:
        pending = {pool.submit(one, s) for s in range(0, total, CHUNK)}
        while pending:
            finished, pending = wait(pending, timeout=0.5, return_when=FIRST_EXCEPTION)
            for fut in finished:
                err = fut.exception()
                if err is not None:
                    stop.set()
                    for other in pending:
                        other.cancel()
                    raise err
            if interrupted():
                stop.set()
                for other in pending:
                    other.cancel()
                raise Stopped()


# ---- HTTPS & URL 検査 ----

class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())


def checked_url(url):
    parsed = urlsplit(url)
    if ALLOW_LOCAL_URLS and parsed.scheme in {"http", "https"} and parsed.hostname in {"127.0.0.1", "localhost"}:
        return parsed
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password or parsed.port not in {None, 443}:
        raise Failure(t("not_https"))
    if parsed.hostname in {"localhost", "metadata.google.internal"}:
        raise Failure(t("private"))
    try:
        addresses = {ipaddress.ip_address(parsed.hostname)}
    except ValueError:
        try:
            found = socket.getaddrinfo(parsed.hostname, 443, type=socket.SOCK_STREAM)
        except OSError:
            raise Failure(t("unresolved", host=parsed.hostname)) from None
        addresses = {ipaddress.ip_address(item[4][0].split("%")[0]) for item in found}
    if any(not ip.is_global for ip in addresses):
        raise Failure(t("private"))
    return parsed


def open_url(url, token="", extra_headers=None, allow_json=False, seen=None):
    first_host = checked_url(url).hostname
    current = url
    for _ in range(11):
        parsed = checked_url(current)
        headers = {"User-Agent": "colab-llm-server/1", **(extra_headers or {})}
        req = urllib.request.Request(current, headers=headers)
        if token and parsed.hostname == first_host:
            req.add_unredirected_header("Authorization", "Bearer " + token)
        try:
            resp = _OPENER.open(req, timeout=60)
        except HTTPError as err:
            if err.code in {301, 302, 303, 307, 308}:
                commit = err.headers.get("X-Repo-Commit") or ""
                if seen is not None and re.fullmatch(r"[0-9a-f]{40}", commit):
                    seen.setdefault("commit", commit)
                loc = err.headers.get("Location")
                err.close()
                if not loc:
                    raise Failure(t("too_many_redirects")) from None
                current = urljoin(current, loc)
                continue
            raise
        commit = resp.headers.get("X-Repo-Commit") or ""
        if seen is not None and re.fullmatch(r"[0-9a-f]{40}", commit):
            seen.setdefault("commit", commit)
        ctype = (resp.headers.get("Content-Type") or "").lower()
        if "text/html" in ctype or (not allow_json and "application/json" in ctype):
            resp.close()
            raise Failure(t("not_a_model"))
        return resp
    raise Failure(t("too_many_redirects"))


def pinned_hf_url(url, commit):
    if not commit:
        return url
    parsed = urlsplit(url)
    parts = parsed.path.split("/")
    if len(parts) > 5 and parts[3] == "resolve":
        parts[4] = commit
        return parsed._replace(path="/".join(parts)).geturl()
    return url


def normalize_hf_file_url(url):
    """Hugging Face の blob/resolve URL を正規化し、(download_url, filename, is_hf) を返す。"""
    parsed = urlsplit(url.strip())
    host = (parsed.hostname or "").removeprefix("www.")
    hf_host = (urlsplit(HF_BASE).hostname or "huggingface.co").removeprefix("www.")
    parts = [unquote(p) for p in parsed.path.split("/") if p]
    if host == hf_host or host == "huggingface.co":
        if len(parts) < 5 or parts[2] not in {"resolve", "blob"}:
            raise Failure(t("hf_url"))
        if any(p in {"", ".", ".."} for p in parts[4:]):
            raise Failure(t("hf_url"))
        rel_file = "/".join(parts[4:])
        base_origin = f"{parsed.scheme}://{parsed.netloc}"
        dl_url = f"{base_origin}/{parts[0]}/{parts[1]}/resolve/{quote(parts[3], safe='')}/{quote(rel_file, safe='/')}"
        return dl_url, parts[-1], True
    if parsed.scheme != "https" and not (ALLOW_LOCAL_URLS and parsed.scheme == "http"):
        raise Failure(t("bad_url", spec=url))
    return url.strip(), (parts[-1] if parts else ""), False


# ---- Drive API クライアント ----

class DriveApi:
    """短期アクセストークン（または Colab 認証）を用いて Drive API v3 で一覧・並列 Range 取得を行う。"""

    def __init__(self, drive_folder, token_file=None, enabled=True, system_python=""):
        self.drive_folder = (drive_folder or "").strip().strip("/")
        self.token_file = Path(token_file) if token_file else None
        self.enabled = enabled
        self.system_python = system_python
        self.token, self.expires, self.failed_until = "", 0.0, 0.0
        self.rejected = ""
        self.folder_cache = {}
        self.tree_cache = (None, [])
        self.lock = threading.Lock()

    def _sent_token(self, now):
        if not self.token_file:
            return ""
        try:
            data = json.loads(self.token_file.read_text(encoding="utf-8"))
            token, expiry = data["token"], float(data["expiry"])
        except (OSError, ValueError, KeyError, TypeError):
            return ""
        if expiry < now + 60 or token == self.rejected or not re.fullmatch(r"[A-Za-z0-9._~+/=-]{20,4096}", token):
            return ""
        return token

    def has_credentials(self):
        if not self.enabled:
            return False
        return bool(self._sent_token(time.time()))

    def access_token(self):
        if not self.enabled:
            raise Failure(t("no_drive_token"))
        with self.lock:
            now = time.time()
            sent = self._sent_token(now)
            if sent:
                return sent
            if self.token and now < self.expires - 300:
                return self.token
            if now < self.failed_until:
                raise Failure(t("no_drive_token"))
            import subprocess
            attempts = []
            if self.system_python:
                script = (
                    "import json, google.auth\nfrom google.auth.transport.requests import Request\n"
                    "c, _ = google.auth.default(scopes=['https://www.googleapis.com/auth/drive.readonly'])\n"
                    "c.refresh(Request())\n"
                    "print(json.dumps({'token': c.token, 'expiry': c.expiry.timestamp() if c.expiry else 0}))\n"
                )
                attempts.append([self.system_python, "-c", script])
            gcloud = shutil.which("gcloud") or ("/tools/google-cloud-sdk/bin/gcloud" if os.access("/tools/google-cloud-sdk/bin/gcloud", os.X_OK) else "")
            if gcloud:
                attempts.append([gcloud, "auth", "print-access-token"])
            for cmd in attempts:
                try:
                    out = subprocess.run(cmd, capture_output=True, text=True, timeout=30).stdout.strip()
                except (OSError, subprocess.TimeoutExpired):
                    continue
                if not out:
                    continue
                try:
                    data = json.loads(out.splitlines()[-1])
                    tok, exp = data["token"], float(data.get("expiry") or 0)
                except (ValueError, KeyError, TypeError):
                    tok, exp = out.splitlines()[-1], 0.0
                if re.fullmatch(r"[A-Za-z0-9._~+/=-]{20,}", tok or ""):
                    self.token = tok
                    self.expires = exp if exp > now else now + 1800
                    return tok
            self.failed_until = now + 600
            raise Failure(t("no_drive_token"))

    def _give_up(self, token):
        with self.lock:
            if token == self._sent_token(time.time()):
                self.rejected = token
            else:
                self.token, self.failed_until = "", time.time() + 600

    def call(self, url, headers=None, timeout=60):
        checked_url(url)
        req = urllib.request.Request(url, headers={"User-Agent": "colab-llm-server/1", **(headers or {})})
        tok = self.access_token()
        req.add_unredirected_header("Authorization", "Bearer " + tok)
        try:
            return _OPENER.open(req, timeout=timeout)
        except HTTPError as err:
            if err.code == 401:
                self._give_up(tok)
            raise

    def _query_children(self, parent_id, name=None, want_folder=None):
        clauses = [f"'{parent_id}' in parents", "trashed = false"]
        if name is not None:
            escaped = name.replace("\\", "\\\\").replace("'", "\\'")
            clauses.append(f"name = '{escaped}'")
        if want_folder is True:
            clauses.append("mimeType = 'application/vnd.google-apps.folder'")
        elif want_folder is False:
            clauses.append("mimeType != 'application/vnd.google-apps.folder'")
        items = []
        page_token = ""
        while True:
            params = {
                "q": " and ".join(clauses),
                "fields": "nextPageToken,files(id,name,size,mimeType)",
                "pageSize": "200",
            }
            if page_token:
                params["pageToken"] = page_token
            with self.call(DRIVE_API_BASE + "?" + urlencode(params)) as resp:
                body = json.loads(resp.read() or b"{}")
            items.extend(body.get("files") or [])
            page_token = body.get("nextPageToken") or ""
            if not page_token:
                break
        return items

    def _models_root_id(self):
        parts = [p for p in self.drive_folder.split("/") if p] + ["models"]
        parent = "root"
        for part in parts:
            key = (parent, part)
            if key in self.folder_cache:
                parent = self.folder_cache[key]
                continue
            found = self._query_children(parent, name=part, want_folder=True)
            if not found:
                raise Failure(t("drive_not_found", name="/".join(parts)))
            parent = self.folder_cache[key] = found[0]["id"]
        return parent

    def lookup_rel(self, rel_path):
        """models/ からの相対パスに対応する (file_id, size_bytes) を返す。"""
        if not model_sources.valid_rel_path(rel_path):
            raise Failure(t("drive_not_found", name=rel_path))
        parent = self._models_root_id()
        parts = rel_path.split("/")
        for part in parts[:-1]:
            key = (parent, part)
            if key in self.folder_cache:
                parent = self.folder_cache[key]
                continue
            found = self._query_children(parent, name=part, want_folder=True)
            if not found:
                raise Failure(t("drive_not_found", name=rel_path))
            parent = self.folder_cache[key] = found[0]["id"]
        files = self._query_children(parent, name=parts[-1], want_folder=False)
        if not files:
            raise Failure(t("drive_not_found", name=rel_path))
        return files[0]["id"], int(files[0].get("size") or 0)

    def list_models_tree(self, ttl=20.0):
        """Drive API だけで MyDrive/<DRIVE_FOLDER>/models 配下の [(rel_path, size), ...] を返す。"""
        now = time.monotonic()
        cached_at, cached = self.tree_cache
        if cached_at is not None and now - cached_at < ttl:
            return list(cached)
        try:
            root_id = self._models_root_id()
        except (Failure, HTTPError, URLError, OSError):
            return []
        results = []

        def walk(folder_id, prefix, depth):
            if depth > 5:
                return
            try:
                children = self._query_children(folder_id)
            except (Failure, HTTPError, URLError, OSError):
                return
            for item in children:
                name = item.get("name") or ""
                if not name or name.startswith(".") or "/" in name or "\\" in name:
                    continue
                rel = f"{prefix}/{name}" if prefix else name
                if item.get("mimeType") == "application/vnd.google-apps.folder":
                    self.folder_cache[(folder_id, name)] = item["id"]
                    walk(item["id"], rel, depth + 1)
                elif name.lower().endswith(".gguf"):
                    results.append((rel, int(item.get("size") or 0)))

        walk(root_id, "", 0)
        self.tree_cache = (time.monotonic(), results)
        return list(results)

    def read_range(self, file_id):
        url = f"{DRIVE_API_BASE}/{quote(file_id, safe='')}?alt=media"

        def reader(start, end):
            with self.call(url, {"Range": f"bytes={start}-{end - 1}"}, timeout=120) as resp:
                if resp.status != 206 and not (start == 0 and resp.status == 200):
                    raise Failure(t("range_unsupported"))
                while True:
                    block = resp.read(4 * 1024 * 1024)
                    if not block:
                        return
                    yield block

        return reader


# ---- モデル管理・高速取得 ----

class ModelManager:
    def __init__(
        self,
        vm_models_dir,
        state_dir,
        drive_models_dir="",
        drive_folder="colab-llm-server",
        use_drive_api=True,
        model_source="drive",
        cache_to_drive=False,
        auto_clean=True,
        catalog_files=(),
        preset_files=(),
        ledger_path="",
        tokens=None,
        system_python="",
        show_progress=True,
    ):
        self.vm_models = Path(vm_models_dir)
        self.vm_models.mkdir(parents=True, exist_ok=True)
        self.state_dir = Path(state_dir)
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.drive_models = Path(drive_models_dir) if drive_models_dir else None
        self.model_source = model_source if model_source in {"drive", "url"} else "drive"
        self.cache_to_drive = bool(cache_to_drive)
        self.auto_clean = bool(auto_clean)
        self.catalog_files = [Path(p) for p in catalog_files if p]
        self.preset_files = [Path(p) for p in preset_files if p]
        self.tokens = dict(tokens or {})
        self.show_progress = show_progress
        self.interrupted = lambda: False

        if not ledger_path:
            if self.drive_mounted():
                ledger_path = self.drive_models.parent / "model-sources.json"
            else:
                ledger_path = self.state_dir / "model-sources.json"
        self.ledger = model_sources.Ledger(ledger_path, self.state_dir / "ledger.lock")
        self.drive_api = DriveApi(
            drive_folder=drive_folder,
            token_file=self.state_dir / "drive-token.json",
            enabled=use_drive_api,
            system_python=system_python,
        )

    def _hf_token(self):
        if "HF_TOKEN" in self.tokens:
            return self.tokens["HF_TOKEN"]
        tok_file = self.state_dir / "tokens.json"
        if tok_file.is_file():
            try:
                return json.loads(tok_file.read_text(encoding="utf-8")).get("HF_TOKEN", "")
            except (OSError, ValueError):
                return ""
        return ""

    def drive_mounted(self):
        if not self.drive_models:
            return False
        # MyDrive 配下が存在すればマウント済みとみなす
        for parent in [self.drive_models] + list(self.drive_models.parents):
            if parent.name == "MyDrive":
                return parent.is_dir()
        return self.drive_models.parent.is_dir()

    def scan_local_tree(self, root):
        if not root or not Path(root).is_dir():
            return []
        root = Path(root)
        found = []
        for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
            dirnames[:] = [d for d in dirnames if not d.startswith(".")]
            rel_dir = Path(dirpath).relative_to(root)
            for name in filenames:
                if name.startswith(".") or name.endswith((".part", ".tmp")):
                    continue
                if not name.lower().endswith(".gguf"):
                    continue
                rel = (rel_dir / name).as_posix() if str(rel_dir) != "." else name
                if not model_sources.valid_rel_path(rel):
                    continue
                full = Path(dirpath) / name
                try:
                    st = full.lstat()
                except OSError:
                    continue
                if os.path.isfile(full) and not os.path.islink(full):
                    found.append((rel, st.st_size))
        return found

    def scan_drive_files(self):
        if self.drive_mounted() and self.drive_models.is_dir():
            return self.scan_local_tree(self.drive_models)
        if self.drive_api.has_credentials():
            return self.drive_api.list_models_tree()
        return []

    def discover_models(self):
        """VM ローカル、Google Drive、台帳、カタログ、プリセットにある全論理モデルを統合して返す。"""
        vm_files = dict(self.scan_local_tree(self.vm_models))
        drive_files = dict(self.scan_drive_files())
        vm_groups = model_sources.group_gguf_files(vm_files.items())
        drive_groups = model_sources.group_gguf_files(drive_files.items())
        ledger_entries = self.ledger.entries()
        ledger_groups = model_sources.group_gguf_files(
            [(k, int(v.get("size") or 0)) for k, v in ledger_entries.items() if k.lower().endswith(".gguf")]
        )
        catalog = model_sources.read_catalog_files(*self.catalog_files)
        presets = model_sources.read_presets_ini(*self.preset_files)
        meta = model_sources.read_model_meta(self.state_dir)

        # 実ファイル ID (owner__repo/stem 等) -> 表示・登録に使う安定した論理 ID (カタログ名やエイリアス) への対応表
        file_to_preferred = {}
        source_to_catalog_id = {item["source"]: cid for cid, item in catalog.items() if item.get("source")}
        for file_id, mdata in meta.items():
            pref = mdata.get("preferred_id") or ""
            if not pref and mdata.get("source") in source_to_catalog_id:
                pref = source_to_catalog_id[mdata["source"]]
            if pref:
                file_to_preferred[file_id] = pref

        combined = {}

        def upsert(mid, **updates):
            cur = combined.setdefault(mid, {
                "id": mid,
                "file_id": mid,
                "on_vm": False,
                "on_drive": False,
                "in_catalog": False,
                "size": 0,
                "primary": f"{mid}.gguf",
                "shards": [f"{mid}.gguf"],
                "mmproj": "",
                "source": "",
            })
            for k, v in updates.items():
                if v or isinstance(v, bool):
                    cur[k] = v

        for mid, g in ledger_groups.items():
            disp = file_to_preferred.get(mid, mid)
            src = (ledger_entries.get(g["primary"]) or {}).get("url", "")
            upsert(disp, file_id=mid, in_catalog=bool(src), size=g["size"], primary=g["primary"],
                   shards=g["shards"], mmproj=g["mmproj"], source=src)

        for mid, g in drive_groups.items():
            if g["complete"]:
                disp = file_to_preferred.get(mid, mid)
                upsert(disp, file_id=mid, on_drive=True, size=g["size"], primary=g["primary"], shards=g["shards"],
                       mmproj=g["mmproj"] or combined.get(disp, {}).get("mmproj", ""))

        for mid, g in vm_groups.items():
            if g["complete"]:
                disp = file_to_preferred.get(mid, mid)
                saved_mm = (meta.get(mid) or {}).get("mmproj_rel", "")
                upsert(disp, file_id=mid, on_vm=True, size=g["size"], primary=g["primary"], shards=g["shards"],
                       mmproj=saved_mm or g["mmproj"] or combined.get(disp, {}).get("mmproj", ""))

        for mid, item in catalog.items():
            cur = combined.get(mid)
            primary = cur["primary"] if cur else (item["filename"] or f"{mid}.gguf")
            upsert(mid, in_catalog=True, primary=primary, source=item["source"],
                   mmproj=item.get("mmproj") or (cur or {}).get("mmproj", ""))

        for mid, opts in presets.items():
            if mid == "*":
                continue
            if "hf" in opts:
                upsert(mid, in_catalog=True, source="hf:" + opts["hf"])
            elif "url" in opts:
                upsert(mid, in_catalog=True, source=opts["url"])
            elif "model" in opts and mid not in combined:
                rel = opts["model"]
                if not rel.startswith("/"):
                    upsert(mid, primary=rel, shards=model_sources.shard_rel_paths(rel))

        return dict(sorted(combined.items()))

    def match_discovered_id(self, name):
        """クライアントや利用者が指定したモデル名を discover_models() の論理 ID に照合する。"""
        discovered = self.discover_models()
        raw = name.strip().strip("/")
        if raw in discovered:
            return raw
        cid = model_sources.canonical_model_id(raw)
        if cid in discovered:
            return cid
        lower = cid.lower()
        for mid, info in discovered.items():
            if mid.lower() == lower or str(info.get("file_id", "")).lower() == lower:
                return mid
        # サブフォルダー省略での末尾ファイル名一致（一意のときのみ）
        base_name = PurePosixPath(cid).name.lower()
        base_matches = [
            mid for mid, info in discovered.items()
            if PurePosixPath(mid).name.lower() == base_name
            or PurePosixPath(str(info.get("file_id", ""))).name.lower() == base_name
        ]
        if len(base_matches) == 1:
            return base_matches[0]
        return ""

    # ---- Hugging Face リポジトリ解決 ----

    def resolve_hf_repo(self, spec_body, explicit_pattern="", explicit_rev="", mmproj_spec=""):
        """'owner/repo[:quant_or_pattern][@rev]' からダウンロード計画を返す。"""
        rev = explicit_rev.strip()
        body = spec_body.strip()
        if "@" in body and not rev:
            body, rev = body.rsplit("@", 1)
        if ":" in body:
            repo, pat = body.split(":", 1)
        else:
            repo, pat = body, ""
        pat = (explicit_pattern or pat).strip()
        if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo):
            raise Failure(t("hf_url"))

        api_url = f"{HF_BASE}/api/models/{repo}"
        if rev:
            api_url += f"/revision/{quote(rev, safe='')}"
        api_url += "?blobs=true"
        try:
            with open_url(api_url, token=self._hf_token(), allow_json=True) as resp:
                info = json.loads(resp.read() or b"{}")
        except HTTPError as err:
            hint = t("hint_auth") if err.code in {401, 403} and not self._hf_token() else ""
            raise Failure(t("http_error", status=err.code, hint=hint)) from None
        except URLError as err:
            raise Failure(str(err.reason)) from None

        commit = info.get("sha") or rev or "main"
        siblings = [
            (s["rfilename"], int(s.get("size") or 0))
            for s in (info.get("siblings") or [])
            if isinstance(s, dict) and str(s.get("rfilename", "")).lower().endswith(".gguf")
        ]
        groups = model_sources.group_gguf_files(siblings)
        if not groups:
            raise Failure(t("hf_no_match", repo=repo, pattern=pat or "*.gguf"))

        chosen = None
        if not pat:
            if len(groups) == 1:
                chosen = next(iter(groups.values()))
            else:
                raise Failure(t("hf_ambiguous", repo=repo, choices=", ".join(sorted(groups)[:8])))
        else:
            pat_lower = pat.lower()
            stem_lower = pat_lower.removesuffix(".gguf")
            if "*" in pat or "?" in pat:
                matched = [
                    g for g in groups.values()
                    if fnmatch.fnmatch(g["primary"].lower(), pat_lower)
                    or fnmatch.fnmatch(PurePosixPath(g["primary"]).name.lower(), pat_lower)
                    or fnmatch.fnmatch(PurePosixPath(g["id"]).name.lower(), stem_lower)
                ]
            else:
                # 1. 完全一致（ID またはファイル名）があれば最優先で確定する
                matched = [
                    g for g in groups.values()
                    if g["id"].lower() == stem_lower
                    or PurePosixPath(g["id"]).name.lower() == stem_lower
                    or PurePosixPath(g["primary"]).name.lower() == pat_lower
                ]
                # 2. 単語境界一致（例: Q4_K_M や INT4-Q4_K）
                if not matched:
                    boundary = re.compile(r"(?<![a-z0-9])" + re.escape(stem_lower) + r"(?![a-z0-9])")
                    matched = [
                        g for g in groups.values()
                        if boundary.search(PurePosixPath(g["id"]).name.lower())
                    ]
                # 3. 部分一致
                if not matched:
                    matched = [g for g in groups.values() if stem_lower in g["id"].lower()]

            # 同リポジトリ内に dflash/dspark/mtp 等の補助ドラフター GGUF が同梱されている場合、明示指定でなければ本体モデルを優先する
            if len(matched) > 1 and not any(k in stem_lower for k in ("dflash", "dspark", "mtp", "draft")):
                non_drafter = [
                    g for g in matched
                    if not re.search(r"(^|[-_/])(dflash[0-9]*|dspark[0-9]*|mtp[0-9]*|drafter)([-_.]|$)", g["id"].lower())
                ]
                if non_drafter:
                    matched = non_drafter

            if not matched:
                raise Failure(t("hf_no_match", repo=repo, pattern=pat))
            if len(matched) > 1:
                raise Failure(t("hf_ambiguous", repo=repo, choices=", ".join(g["id"] for g in matched[:8])))
            chosen = matched[0]

        size_map = dict(siblings)
        repo_folder = repo.replace("/", "__")

        def to_local_rel(rfile):
            return f"{repo_folder}/{PurePosixPath(rfile).name}"

        files_plan = []
        for rfile in chosen["shards"]:
            dl_url = f"{HF_BASE}/{repo}/resolve/{quote(commit, safe='')}/{quote(rfile, safe='/')}"
            files_plan.append({
                "rel": to_local_rel(rfile),
                "size": size_map.get(rfile, 0),
                "url": dl_url,
            })

        mm_item = self._resolve_mmproj_plan(
            mmproj_spec=mmproj_spec,
            same_repo=repo,
            same_commit=commit,
            same_siblings=siblings,
            auto_rfile=chosen.get("mmproj", ""),
        )
        mmproj_rel = ""
        if mm_item:
            mmproj_rel = mm_item["rel"]
            files_plan.append(mm_item)

        primary_rel = files_plan[0]["rel"]
        return {
            "id": model_sources.canonical_model_id(primary_rel),
            "primary": primary_rel,
            "mmproj": mmproj_rel,
            "files": files_plan,
            "recorded_source": f"hf:{repo}:{pat}" if pat else f"hf:{repo}",
        }

    def _query_hf_siblings(self, repo, rev=""):
        if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo):
            raise Failure(t("hf_url"))
        api_url = f"{HF_BASE}/api/models/{repo}"
        if rev:
            api_url += f"/revision/{quote(rev, safe='')}"
        api_url += "?blobs=true"
        try:
            with open_url(api_url, token=self._hf_token(), allow_json=True) as resp:
                info = json.loads(resp.read() or b"{}")
        except HTTPError as err:
            hint = t("hint_auth") if err.code in {401, 403} and not self._hf_token() else ""
            raise Failure(t("http_error", status=err.code, hint=hint)) from None
        except URLError as err:
            raise Failure(str(err.reason)) from None
        commit = info.get("sha") or rev or "main"
        siblings = [
            (s["rfilename"], int(s.get("size") or 0))
            for s in (info.get("siblings") or [])
            if isinstance(s, dict) and str(s.get("rfilename", "")).lower().endswith(".gguf")
        ]
        return commit, siblings

    def _resolve_mmproj_plan(self, mmproj_spec="", same_repo="", same_commit="", same_siblings=None, auto_rfile=""):
        """同一リポジトリ・別 HF リポジトリ (hf:... または owner/repo)・直接 URL (https://...)・Drive パスのいずれからでも mmproj を解決する。"""
        spec = (mmproj_spec or "").strip()
        if spec.lower() == "none":
            return None

        # hf: が省略された owner/repo[:pattern][@rev] 形式も、ローカル/Drive に該当 .gguf が無ければ HF リポジトリとして扱う
        if (
            spec
            and not spec.startswith(("hf:", "https://", "http://", "drive:", "/"))
            and re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+(?:[:@][^\s]+)?", spec)
            and not spec.split(":", 1)[0].split("@", 1)[0].lower().endswith(".gguf")
        ):
            cand_rel = spec + ("" if spec.lower().endswith(".gguf") else ".gguf")
            if ":" in spec or "@" in spec or not (
                (self.vm_models / cand_rel).is_file()
                or (self.drive_mounted() and (self.drive_models / cand_rel).is_file())
            ):
                spec = "hf:" + spec

        # 1. 別または明示された Hugging Face リポジトリ (例: hf:meta-models/Muse-Glimmer-1.5-30B-GGUF[:pattern][@rev])
        if spec.startswith("hf:"):
            body = spec[3:].strip()
            rev = ""
            if "@" in body:
                body, rev = body.rsplit("@", 1)
            if ":" in body:
                mm_repo, mm_pat = body.split(":", 1)
            else:
                mm_repo, mm_pat = body, ""
            commit, siblings = self._query_hf_siblings(mm_repo.strip(), rev.strip())
            size_map = dict(siblings)
            mm_all = [r for r, _ in siblings if model_sources.is_mmproj_filename(r)]
            if mm_pat:
                pl = mm_pat.lower()
                pool = mm_all or [r for r, _ in siblings]
                if "*" in mm_pat or "?" in mm_pat:
                    cands = [r for r in pool if fnmatch.fnmatch(r.lower(), pl) or fnmatch.fnmatch(PurePosixPath(r).name.lower(), pl)]
                else:
                    cands = [r for r in pool if PurePosixPath(r).name.lower() == pl or PurePosixPath(r).stem.lower() == pl]
                    if not cands:
                        cands = [r for r in pool if pl in r.lower()]
            else:
                cands = mm_all
            if not cands:
                raise Failure(t("hf_no_mmproj", repo=mm_repo))
            prefer = [r for r in cands if "f16" in r.lower() or "bf16" in r.lower()]
            chosen_r = (prefer or cands)[0]
            rel = f"{mm_repo.strip().replace('/', '__')}/{PurePosixPath(chosen_r).name}"
            return {
                "rel": rel,
                "size": size_map.get(chosen_r, 0),
                "url": f"{HF_BASE}/{mm_repo.strip()}/resolve/{quote(commit, safe='')}/{quote(chosen_r, safe='/')}",
            }

        # 2. 直接の URL (例: https://huggingface.co/.../blob/main/mmproj-....gguf)
        if spec.startswith(("https://", "http://")):
            dl_url, fname, is_hf = normalize_hf_file_url(spec)
            if not fname:
                raise Failure(t("bad_url", spec=spec))
            if not fname.lower().endswith(".gguf"):
                fname += ".gguf"
            if is_hf:
                uparts = [unquote(p) for p in urlsplit(dl_url).path.split("/") if p]
                rel = f"{uparts[0]}__{uparts[1]}/{fname}" if len(uparts) >= 2 else fname
            else:
                rel = fname
            return {"rel": rel, "size": 0, "url": dl_url}

        # 3. 同一 HF リポジトリ内の自動検出またはファイル名部分指定
        siblings = list(same_siblings or [])
        if siblings and same_repo:
            size_map = dict(siblings)
            mm_rfile = ""
            if spec and spec != "auto":
                sl = spec.removeprefix("drive:").lower()
                cands = [r for r, _ in siblings if sl in r.lower() and model_sources.is_mmproj_filename(r)]
                if cands:
                    mm_rfile = cands[0]
            elif auto_rfile:
                mm_rfile = auto_rfile
            else:
                all_mm = [r for r, _ in siblings if model_sources.is_mmproj_filename(r)]
                if all_mm:
                    f16 = [r for r in all_mm if "f16" in r.lower() or "bf16" in r.lower()]
                    mm_rfile = (f16 or all_mm)[0]
            if mm_rfile:
                rel = f"{same_repo.replace('/', '__')}/{PurePosixPath(mm_rfile).name}"
                return {
                    "rel": rel,
                    "size": size_map.get(mm_rfile, 0),
                    "url": f"{HF_BASE}/{same_repo}/resolve/{quote(same_commit or 'main', safe='')}/{quote(mm_rfile, safe='/')}",
                }

        # 4. VM ローカルまたは Google Drive 上のパス / ファイル名
        if not spec or spec == "auto":
            if auto_rfile and model_sources.valid_rel_path(auto_rfile):
                l_ent = self.ledger.entries().get(auto_rfile) or {}
                return {"rel": auto_rfile, "size": int(l_ent.get("size") or 0), "url": l_ent.get("url", "")}
            return None

        rel = spec.removeprefix("drive:").strip("/")
        if not rel.lower().endswith(".gguf"):
            rel += ".gguf"
        # サブフォルダーが省略されている場合、VM や Drive 上にある同名 mmproj を探す
        all_known = dict(self.scan_drive_files())
        all_known.update(dict(self.scan_local_tree(self.vm_models)))
        if rel not in all_known and "/" not in rel:
            matches = [k for k in all_known if PurePosixPath(k).name.lower() == rel.lower()]
            if len(matches) == 1:
                rel = matches[0]
        if model_sources.valid_rel_path(rel):
            l_ent = self.ledger.entries().get(rel) or {}
            return {"rel": rel, "size": int(all_known.get(rel) or l_ent.get("size") or 0), "url": l_ent.get("url", "")}
        return None

    # ---- 空き容量確保 (LRU) ----

    def _free_bytes(self):
        return shutil.disk_usage(self.vm_models).free

    def _evict_lru(self, needed, keep_rels, before_evict=None):
        if self._free_bytes() >= needed + SPARE:
            return True
        if not self.auto_clean:
            return False
        if before_evict:
            try:
                before_evict()
            except Exception:
                pass
        candidates = []
        for rel, size in self.scan_local_tree(self.vm_models):
            if rel in keep_rels:
                continue
            full = self.vm_models / rel
            try:
                mtime = full.stat().st_mtime
            except OSError:
                continue
            candidates.append((mtime, rel, size, full))
        candidates.sort(key=lambda x: x[0])
        for _, rel, size, full in candidates:
            if self._free_bytes() >= needed + SPARE:
                return True
            try:
                full.unlink()
                print(f"[model] {t('evicted', name=rel, size=model_sources.size_text(size))}", flush=True)
            except OSError:
                continue
        return self._free_bytes() >= needed + SPARE

    # ---- 単一ファイルの取得 ----

    def _fetch_single_file(self, rel_path, expected_size=0, url="", allow_drive=True, to_drive=False):
        if not model_sources.valid_rel_path(rel_path):
            raise Failure(t("bad_url", spec=rel_path))
        target = self.vm_models / rel_path
        if target.is_file():
            if not expected_size or target.stat().st_size == expected_size:
                try:
                    os.utime(target, None)
                except OSError:
                    pass
                if to_drive:
                    self._copy_vm_file_to_drive(rel_path)
                return target

        drive_fuse_file = None
        if allow_drive and self.drive_mounted():
            cand = self.drive_models / rel_path
            if cand.is_file():
                drive_fuse_file = cand
                if not expected_size:
                    expected_size = cand.stat().st_size

        ledger_entry = self.ledger.entries().get(rel_path) or {}
        if not url and ledger_entry.get("url"):
            if not drive_fuse_file or int(ledger_entry.get("size") or 0) in {0, expected_size}:
                url = ledger_entry["url"]
        if not expected_size and ledger_entry.get("size"):
            expected_size = int(ledger_entry["size"])

        drive_methods = []
        if allow_drive:
            if self.drive_api.enabled and (
                drive_fuse_file is not None or (not self.drive_mounted() and self.drive_api.has_credentials())
            ):
                drive_methods.append("drive_api")
            if drive_fuse_file is not None:
                drive_methods.append("drive_copy")
        url_methods = ["url"] if url else []
        methods = (url_methods + drive_methods) if self.model_source == "url" else (drive_methods + url_methods)
        if not methods:
            raise Failure(t("not_found", spec=rel_path))

        target.parent.mkdir(parents=True, exist_ok=True)
        last_reason = ""
        for method in methods:
            part = target.parent / f".llm-{secrets.token_hex(8)}.part"
            progress = Progress(self.show_progress)
            fd = os.open(part, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
            try:
                if method == "drive_api":
                    self._fill_from_drive_api(rel_path, fd, expected_size, progress)
                elif method == "drive_copy":
                    self._fill_from_drive_fuse(drive_fuse_file, fd, progress)
                else:
                    self._fill_from_url(rel_path, url, fd, expected_size, progress)
                os.fsync(fd)
                os.close(fd)
                fd = None
                progress.end_line()
                os.replace(part, target)
                if (to_drive or (method == "url" and self.cache_to_drive)) and self.drive_mounted():
                    self._copy_vm_file_to_drive(rel_path)
                elif to_drive and not self.drive_mounted():
                    raise Failure(t("no_drive_mount"))
                return target
            except Stopped:
                progress.end_line()
                raise
            except (Failure, OSError, HTTPError, URLError, ValueError) as err:
                progress.end_line()
                last_reason = str(err) or type(err).__name__
                if len(methods) > 1:
                    print(f"[model] {rel_path} ({method}): {last_reason}", flush=True)
            finally:
                if fd is not None:
                    os.close(fd)
                part.unlink(missing_ok=True)
        raise Failure(last_reason or t("not_found", spec=rel_path))

    def _fill_from_drive_api(self, rel_path, fd, expected_size, progress):
        file_id, api_size = self.drive_api.lookup_rel(rel_path)
        if expected_size and api_size != expected_size:
            raise Failure(t("size_mismatch", expected=expected_size, actual=api_size))
        progress.start(f"{t('downloading_drive_api')} {PurePosixPath(rel_path).name}", api_size)
        parallel_fill(fd, api_size, self.drive_api.read_range(file_id), progress, self.interrupted, WORKERS_DRIVE_API)

    def _fill_from_drive_fuse(self, source_path, fd, progress):
        size = source_path.stat().st_size
        progress.start(f"{t('copying_drive')} {source_path.name}", size)
        src_fd = os.open(source_path, os.O_RDONLY)
        try:
            def reader(start, end):
                pos = start
                while pos < end:
                    blk = os.pread(src_fd, min(8 * 1024 * 1024, end - pos), pos)
                    if not blk:
                        return
                    pos += len(blk)
                    yield blk

            parallel_fill(fd, size, reader, progress, self.interrupted, WORKERS_FUSE)
        finally:
            os.close(src_fd)

    def _fill_from_url(self, rel_path, url, fd, expected_size, progress):
        dl_url, _, is_hf = normalize_hf_file_url(url)
        tok = self._hf_token() if is_hf else ""
        seen = {}
        try:
            resp = open_url(dl_url, token=tok, seen=seen)
        except HTTPError as err:
            hint = t("hint_auth") if err.code in {401, 403} and is_hf and not tok else ""
            raise Failure(t("http_error", status=err.code, hint=hint)) from None
        except URLError as err:
            raise Failure(str(err.reason)) from None

        digest = hashlib.sha256()
        written = 0
        with resp:
            cl = resp.headers.get("Content-Length", "")
            total = int(cl) if cl.isdigit() else expected_size
            progress.start(f"{t('downloading_url')} {PurePosixPath(rel_path).name}", total)
            while True:
                if self.interrupted():
                    raise Stopped()
                chunk = resp.read(4 * 1024 * 1024)
                if not chunk:
                    break
                write_all(fd, chunk)
                written += len(chunk)
                digest.update(chunk)
                progress.advance(len(chunk))
        if written == 0:
            raise Failure(t("empty"))
        if total and written != total:
            raise Failure(t("size_mismatch", expected=total, actual=written))
        pinned = pinned_hf_url(dl_url, seen.get("commit", "")) if is_hf else dl_url
        self.ledger.record(rel_path, url=pinned, sha256=digest.hexdigest(), size=written)

    def _copy_vm_file_to_drive(self, rel_path):
        if not self.drive_mounted():
            raise Failure(t("no_drive_mount"))
        src = self.vm_models / rel_path
        dst = self.drive_models / rel_path
        if dst.is_file() and dst.stat().st_size == src.stat().st_size:
            return
        dst.parent.mkdir(parents=True, exist_ok=True)
        part = dst.parent / f".llm-{secrets.token_hex(8)}.part"
        progress = Progress(self.show_progress)
        size = src.stat().st_size
        progress.start(f"{t('copying_to_drive')} {src.name}", size)
        try:
            with src.open("rb") as f_in, part.open("wb") as f_out:
                while True:
                    if self.interrupted():
                        raise Stopped()
                    buf = f_in.read(16 * 1024 * 1024)
                    if not buf:
                        break
                    f_out.write(buf)
                    progress.advance(len(buf))
            progress.end_line()
            os.replace(part, dst)
        finally:
            progress.end_line()
            part.unlink(missing_ok=True)

    # ---- モデル全体の解決と取得 ----

    def plan_model(self, spec="", repo="", pattern="", revision="", mmproj_spec=""):
        """モデル指定文字列を解決し、取得すべきファイルリストを含む計画辞書を返す。"""
        spec = (spec or "").strip()
        repo = (repo or "").strip()
        aliases = []

        # カタログやプリセットのエイリアス・外部 mmproj 設定を展開
        catalog = model_sources.read_catalog_files(*self.catalog_files)
        presets = model_sources.read_presets_ini(*self.preset_files)
        cid = model_sources.canonical_model_id(spec)
        base_cid = PurePosixPath(cid).name

        for p_key in (cid, base_cid):
            if p_key in presets and not mmproj_spec and presets[p_key].get("mmproj"):
                mmproj_spec = presets[p_key]["mmproj"]

        # spec が既にステージ済みの実 ID (owner__repo/stem) で、カタログ側に対応行がある場合も mmproj を引き継ぐ
        meta = model_sources.read_model_meta(self.state_dir)
        for m_alias in (meta.get(cid) or {}).get("aliases") or []:
            if m_alias in catalog and not mmproj_spec and catalog[m_alias].get("mmproj"):
                mmproj_spec = catalog[m_alias]["mmproj"]
            if m_alias in presets and not mmproj_spec and presets[m_alias].get("mmproj"):
                mmproj_spec = presets[m_alias]["mmproj"]

        if repo and not spec.startswith(("https://", "http://", "hf:", "drive:")):
            return self.resolve_hf_repo(repo, explicit_pattern=pattern or spec, explicit_rev=revision, mmproj_spec=mmproj_spec)

        if cid in presets and not (self.vm_models / f"{cid}.gguf").is_file():
            popts = presets[cid]
            if "hf" in popts:
                plan = self.resolve_hf_repo(popts["hf"], explicit_rev=revision, mmproj_spec=mmproj_spec)
                plan["preferred_id"] = cid
                plan["aliases"] = [cid]
                return plan
            if "url" in popts:
                aliases.append(cid)
                spec = popts["url"]

        if cid in catalog and not spec.startswith(("https://", "http://", "hf:", "drive:")):
            c_item = catalog[cid]
            aliases.append(cid)
            if not mmproj_spec and c_item.get("mmproj"):
                mmproj_spec = c_item["mmproj"]
            discovered = self.discover_models()
            d_entry = discovered.get(cid)
            if not (d_entry and (d_entry["on_vm"] or d_entry["on_drive"])):
                c_src = c_item["source"]
                if c_src.startswith("hf:"):
                    plan = self.resolve_hf_repo(c_src[3:], explicit_rev=revision, mmproj_spec=mmproj_spec)
                    plan["preferred_id"] = cid
                    plan["aliases"] = aliases
                    return plan
                plan = self._plan_from_url(c_src, explicit_filename=c_item["filename"], mmproj_spec=mmproj_spec)
                plan["preferred_id"] = cid
                plan["aliases"] = aliases
                return plan

        if spec.startswith("hf:"):
            pref_id = ""
            # カタログに同じ hf: ソースが登録されていれば、そのカタログ ID・mmproj・エイリアスも引き継ぐ
            for k, c_item in catalog.items():
                if c_item["source"] == spec:
                    pref_id = pref_id or k
                    aliases.append(k)
                    if not mmproj_spec and c_item.get("mmproj"):
                        mmproj_spec = c_item["mmproj"]
            plan = self.resolve_hf_repo(spec[3:], explicit_pattern=pattern, explicit_rev=revision, mmproj_spec=mmproj_spec)
            if pref_id:
                plan["preferred_id"] = pref_id
            plan["aliases"] = aliases
            return plan

        if spec.startswith(("https://", "http://")):
            pref_id = ""
            for k, c_item in catalog.items():
                if c_item["source"] == spec:
                    pref_id = pref_id or k
                    aliases.append(k)
                    if not mmproj_spec and c_item.get("mmproj"):
                        mmproj_spec = c_item["mmproj"]
            plan = self._plan_from_url(spec, mmproj_spec=mmproj_spec)
            if pref_id:
                plan["preferred_id"] = pref_id
            plan["aliases"] = aliases
            return plan

        # drive: 明示パス または /content/drive/MyDrive/... パス
        rel = spec
        if rel.startswith("drive:"):
            rel = rel[6:].strip("/")
        elif self.drive_models and rel.startswith(str(self.drive_models) + "/"):
            rel = rel[len(str(self.drive_models)) + 1:]
        elif "/MyDrive/" in rel:
            after = rel.split("/MyDrive/", 1)[1]
            prefix = f"{self.drive_api.drive_folder}/models/"
            if after.startswith(prefix):
                rel = after[len(prefix):]

        matched_id = self.match_discovered_id(rel)
        if matched_id:
            info = self.discover_models()[matched_id]
            file_id = info.get("file_id") or matched_id
            for p_key in (matched_id, file_id, PurePosixPath(matched_id).name, PurePosixPath(file_id).name):
                if p_key in presets and not mmproj_spec and presets[p_key].get("mmproj"):
                    mmproj_spec = presets[p_key]["mmproj"]
                if p_key in catalog and not mmproj_spec and catalog[p_key].get("mmproj"):
                    mmproj_spec = catalog[p_key]["mmproj"]
            src_url = info.get("source", "")
            if src_url.startswith("hf:") and not info["on_vm"] and not info["on_drive"]:
                plan = self.resolve_hf_repo(src_url[3:], explicit_rev=revision, mmproj_spec=mmproj_spec)
                plan["preferred_id"] = matched_id
                plan["aliases"] = list(set(aliases + [matched_id]))
                return plan
            if src_url.startswith(("https://", "http://")) and not info["on_vm"] and not info["on_drive"]:
                plan = self._plan_from_url(src_url, explicit_filename=PurePosixPath(info["primary"]).name, mmproj_spec=mmproj_spec)
                plan["preferred_id"] = matched_id
                plan["aliases"] = list(set(aliases + [matched_id]))
                return plan
            ledger_entries = self.ledger.entries()
            files_plan = []
            for s_rel in info["shards"]:
                l_ent = ledger_entries.get(s_rel) or {}
                files_plan.append({"rel": s_rel, "size": int(l_ent.get("size") or 0), "url": l_ent.get("url", "")})
            mm_item = self._resolve_mmproj_plan(mmproj_spec=mmproj_spec, auto_rfile=info.get("mmproj", ""))
            mm_rel = ""
            if mm_item:
                mm_rel = mm_item["rel"]
                files_plan.append(mm_item)
            return {
                "id": file_id,
                "preferred_id": matched_id if matched_id != file_id else "",
                "primary": info["primary"],
                "mmproj": mm_rel,
                "files": files_plan,
                "recorded_source": src_url,
                "aliases": aliases,
            }

        # まだ一覧キャッシュに無い Drive 上の単一/分割パスを直接試す
        if not rel.lower().endswith(".gguf"):
            rel += ".gguf"
        if not model_sources.valid_rel_path(rel):
            raise Failure(t("bad_url", spec=spec))
        shards = model_sources.shard_rel_paths(rel)
        files_plan = [{"rel": s, "size": 0, "url": ""} for s in shards]
        mm_item = self._resolve_mmproj_plan(mmproj_spec=mmproj_spec)
        mm_rel = ""
        if mm_item:
            mm_rel = mm_item["rel"]
            files_plan.append(mm_item)
        return {
            "id": model_sources.canonical_model_id(shards[0]),
            "primary": shards[0],
            "mmproj": mm_rel,
            "files": files_plan,
            "recorded_source": "",
            "aliases": aliases,
        }

    def _plan_from_url(self, url, explicit_filename="", mmproj_spec=""):
        dl_url, inferred_name, _ = normalize_hf_file_url(url)
        fname = explicit_filename or inferred_name
        if not fname:
            raise Failure(t("bad_url", spec=url))
        if not fname.lower().endswith(".gguf"):
            fname += ".gguf"
        if not model_sources.valid_rel_path(fname) or "/" in fname:
            raise Failure(t("bad_url", spec=fname))

        shards = model_sources.shard_rel_paths(fname)
        files_plan = []
        if len(shards) > 1:
            base_prefix = dl_url.rsplit("/", 1)[0]
            for s in shards:
                files_plan.append({"rel": s, "size": 0, "url": f"{base_prefix}/{quote(s, safe='')}"})
        else:
            files_plan.append({"rel": fname, "size": 0, "url": dl_url})

        mm_item = self._resolve_mmproj_plan(mmproj_spec=mmproj_spec)
        mm_rel = ""
        if mm_item:
            mm_rel = mm_item["rel"]
            files_plan.append(mm_item)

        return {
            "id": model_sources.canonical_model_id(shards[0]),
            "primary": shards[0],
            "mmproj": mm_rel,
            "files": files_plan,
            "recorded_source": url,
        }

    def ensure_model(self, spec="", repo="", pattern="", revision="", mmproj_spec="", to_drive=False, before_evict=None):
        """モデル一式を VM ローカル SSD へ用意し、パス情報を返す。"""
        plan = self.plan_model(spec=spec, repo=repo, pattern=pattern, revision=revision, mmproj_spec=mmproj_spec)
        lock_file = self.state_dir / ("fetch-" + hashlib.sha1(plan["id"].encode()).hexdigest()[:16] + ".lock")
        with model_sources.locked(lock_file):
            keep_rels = {item["rel"] for item in plan["files"]}
            missing_bytes = 0
            for item in plan["files"]:
                rel = item["rel"]
                vm_file = self.vm_models / rel
                if vm_file.is_file():
                    continue
                sz = item["size"]
                if not sz and self.drive_mounted() and (self.drive_models / rel).is_file():
                    sz = (self.drive_models / rel).stat().st_size
                elif not sz and self.drive_api.has_credentials():
                    try:
                        _, sz = self.drive_api.lookup_rel(rel)
                    except (Failure, HTTPError, URLError, OSError):
                        sz = 0
                item["size"] = sz
                missing_bytes += sz

            if missing_bytes > 0 and not self._evict_lru(missing_bytes, keep_rels, before_evict=before_evict):
                # ローカル SSD に入りきらない場合、全ファイルが FUSE マウント上にあれば直接読み込みにフォールバック
                if self.drive_mounted() and all((self.drive_models / item["rel"]).is_file() for item in plan["files"]):
                    print(f"[model] {t('direct_fuse', name=plan['id'])}", flush=True)
                    mm_path = str(self.drive_models / plan["mmproj"]) if plan["mmproj"] else ""
                    public_id = plan.get("preferred_id") or plan["id"]
                    return {
                        "id": public_id,
                        "file_id": plan["id"],
                        "model_path": str(self.drive_models / plan["primary"]),
                        "mmproj_path": mm_path,
                        "direct_fuse": True,
                        "recorded_source": plan["recorded_source"],
                    }
                raise Failure(t("no_space", need=model_sources.size_text(missing_bytes),
                                free=model_sources.size_text(self._free_bytes())))

            for item in plan["files"]:
                self._fetch_single_file(
                    rel_path=item["rel"],
                    expected_size=item["size"],
                    url=item["url"],
                    to_drive=to_drive,
                )

            mm_path = str(self.vm_models / plan["mmproj"]) if plan["mmproj"] else ""
            public_id = plan.get("preferred_id") or plan["id"]
            model_sources.update_model_meta(
                self.state_dir,
                plan["id"],
                mmproj_rel=plan["mmproj"],
                mmproj_path=mm_path,
                preferred_id=plan.get("preferred_id", ""),
                source=plan.get("recorded_source", ""),
                aliases=plan.get("aliases") or (),
            )
            return {
                "id": public_id,
                "file_id": plan["id"],
                "model_path": str(self.vm_models / plan["primary"]),
                "mmproj_path": mm_path,
                "direct_fuse": False,
                "recorded_source": plan["recorded_source"],
            }


def _load_tokens_stdin():
    data = sys.stdin.read().strip()
    if not data:
        return {}
    try:
        parsed = json.loads(data)
        return parsed if isinstance(parsed, dict) else {}
    except ValueError:
        return {}


def main():
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("list", "ensure", "download"):
        p = sub.add_parser(name)
        p.add_argument("--models", required=True)
        p.add_argument("--drive-models", default="")
        p.add_argument("--drive-folder", default="colab-llm-server")
        p.add_argument("--state", required=True)
        p.add_argument("--use-drive-api", default="1")
        p.add_argument("--model-source", default="drive")
        p.add_argument("--cache-drive", default="0")
        p.add_argument("--auto-clean", default="1")
        p.add_argument("--catalog", action="append", default=[])
        p.add_argument("--preset", action="append", default=[])
        p.add_argument("--tokens-stdin", action="store_true")
        if name in ("ensure", "download"):
            p.add_argument("--spec", default="")
            p.add_argument("--repo", default="")
            p.add_argument("--pattern", default="")
            p.add_argument("--revision", default="")
            p.add_argument("--mmproj", default="")
            p.add_argument("--to-drive", action="store_true")
            p.add_argument("--json-out", default="")

    args = parser.parse_args()
    cancelled = False

    def on_sig(*_):
        nonlocal cancelled
        cancelled = True

    signal.signal(signal.SIGINT, on_sig)
    signal.signal(signal.SIGTERM, on_sig)

    tokens = _load_tokens_stdin() if args.tokens_stdin else {}
    mgr = ModelManager(
        vm_models_dir=args.models,
        state_dir=args.state,
        drive_models_dir=args.drive_models,
        drive_folder=args.drive_folder,
        use_drive_api=(args.use_drive_api == "1"),
        model_source=args.model_source,
        cache_to_drive=(args.cache_drive == "1"),
        auto_clean=(args.auto_clean == "1"),
        catalog_files=args.catalog,
        preset_files=args.preset,
        tokens=tokens,
        show_progress=(args.command != "list"),
    )
    mgr.interrupted = lambda: cancelled

    try:
        if args.command == "list":
            print(json.dumps(list(mgr.discover_models().values()), ensure_ascii=False))
            return 0

        res = mgr.ensure_model(
            spec=args.spec,
            repo=args.repo,
            pattern=args.pattern,
            revision=args.revision,
            mmproj_spec=args.mmproj,
            to_drive=args.to_drive,
        )
        if args.command == "download":
            msg_key = "saved_drive" if args.to_drive else "saved_runtime"
            print(t(msg_key, path=res["model_path"]), flush=True)
        if args.json_out:
            Path(args.json_out).write_text(json.dumps(res, ensure_ascii=False), encoding="utf-8")
        elif args.command == "ensure":
            print(json.dumps(res, ensure_ascii=False), flush=True)
        return 0
    except Stopped:
        print(t("cancelled"), file=sys.stderr, flush=True)
        return 130
    except Failure as err:
        print(err, file=sys.stderr, flush=True)
        return 1


if __name__ == "__main__":
    sys.exit(main())
