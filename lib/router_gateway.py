"""Colab VM 上で動く Router モード用オンデマンド取得ゲートウェイ。

手元から SSH トンネルで届く 127.0.0.1:REMOTE_PORT で待ち受け、背後の llama-server (127.0.0.1:BACKEND_PORT) へ中継する。
  - GET /v1/models, GET /models:
      VM 上のモデル + Google Drive 上の GGUF + カタログ/台帳のモデルを統合して返す。
  - POST /v1/chat/completions, /v1/completions, /v1/embeddings, /v1/messages, /models/load 等:
      指定された model がまだ VM ローカル SSD (/content/models) に無い場合、Drive API 並列ダウンロード等で
      高速取得してから models.ini を更新して llama-server にロードさせ、応答をストリーミング中継する。
"""

import argparse
import hmac
import http.client
import http.server
import json
import os
from pathlib import Path, PurePosixPath
import shlex
import signal
import subprocess
import sys
import threading
import time

import model_fetch
import model_sources

INTERCEPT_POST_PATHS = {
    "/v1/chat/completions",
    "/chat/completions",
    "/v1/completions",
    "/completions",
    "/v1/embeddings",
    "/embeddings",
    "/v1/rerank",
    "/v1/reranking",
    "/rerank",
    "/reranking",
    "/v1/messages",
    "/models/load",
}

HOP_BY_HOP_HEADERS = {
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailers",
    "transfer-encoding",
    "upgrade",
}


class RouterSupervisor:
    def __init__(self, args, manager):
        self.args = args
        self.manager = manager
        self.state_dir = Path(args.state)
        self.models_ini_path = self.state_dir / "models.ini"
        self.api_key = self._read_secret_file(self.state_dir / "api-key")

        self.lock = threading.RLock()
        self.cond = threading.Condition(self.lock)
        self.active_requests = 0
        self.staging_count = 0
        self.reloading = False
        self.stopping = False

        self.proc = None
        self.registered_ids = set()
        self.direct_fuse_records = {}
        self.model_locks = {}

        if args.preload_json and Path(args.preload_json).is_file():
            try:
                pre = json.loads(Path(args.preload_json).read_text(encoding="utf-8"))
                if pre.get("direct_fuse") and pre.get("id"):
                    self.direct_fuse_records[pre["id"]] = pre
            except (OSError, ValueError):
                pass

    @staticmethod
    def _read_secret_file(path):
        try:
            return Path(path).read_text(encoding="utf-8").strip()
        except OSError:
            return ""

    def check_auth(self, headers):
        if not self.api_key:
            return True
        auth = headers.get("Authorization") or ""
        candidate = ""
        if auth.lower().startswith("bearer "):
            candidate = auth[7:].strip()
        elif headers.get("X-Api-Key"):
            candidate = headers.get("X-Api-Key").strip()
        return bool(candidate) and hmac.compare_digest(candidate.encode("utf-8"), self.api_key.encode("utf-8"))

    def _configured_mmproj_spec(self, mid, presets, catalog, meta_entry):
        for key in [mid, PurePosixPath(mid).name] + list(meta_entry.get("aliases") or []):
            if key in presets and presets[key].get("mmproj"):
                return presets[key]["mmproj"]
            if key in catalog and catalog[key].get("mmproj"):
                return catalog[key]["mmproj"]
        return ""

    def _build_staged_sections(self):
        presets = model_sources.read_presets_ini(*self.manager.preset_files)
        catalog = model_sources.read_catalog_files(*self.manager.catalog_files)
        meta = model_sources.read_model_meta(self.state_dir)
        vm_files = self.manager.scan_local_tree(self.manager.vm_models)
        vm_groups = model_sources.group_gguf_files(vm_files)

        sections = {}
        for mid, g in vm_groups.items():
            if not g["complete"]:
                continue
            m_entry = meta.get(mid) or {}
            opts = dict(presets.get("*", {}))
            for key in list(m_entry.get("aliases") or []) + [PurePosixPath(mid).name, mid]:
                if key in presets:
                    opts.update(presets[key])
            # model / url / hf のうち llama-server に渡す実ファイルパスで上書き
            opts.pop("url", None)
            opts.pop("hf", None)
            opts["model"] = str(self.manager.vm_models / g["primary"])

            mm_cfg = opts.pop("mmproj", "") or self._configured_mmproj_spec(mid, presets, catalog, m_entry)
            mm_resolved = ""
            if mm_cfg.lower() != "none":
                # 1. model-meta.json に記録された取得済み mmproj
                if m_entry.get("mmproj_rel") and (self.manager.vm_models / m_entry["mmproj_rel"]).is_file():
                    mm_resolved = str(self.manager.vm_models / m_entry["mmproj_rel"])
                elif m_entry.get("mmproj_path") and Path(m_entry["mmproj_path"]).is_file():
                    mm_resolved = m_entry["mmproj_path"]
                # 2. presets 等に直接ローカルファイル名 / パスが書かれている場合
                elif mm_cfg and not mm_cfg.startswith(("hf:", "https://", "http://")):
                    rel_mm = mm_cfg.removeprefix("drive:").strip("/")
                    if not rel_mm.lower().endswith(".gguf"):
                        rel_mm += ".gguf"
                    if mm_cfg.startswith("/") and Path(mm_cfg).is_file():
                        mm_resolved = mm_cfg
                    elif (self.manager.vm_models / rel_mm).is_file():
                        mm_resolved = str(self.manager.vm_models / rel_mm)
                # 3. 同一サブフォルダー内の自動検出
                elif not mm_cfg and g.get("mmproj") and (self.manager.vm_models / g["mmproj"]).is_file():
                    mm_resolved = str(self.manager.vm_models / g["mmproj"])
            if mm_resolved:
                opts["mmproj"] = mm_resolved
            sections[mid] = opts

        for mid, rec in list(self.direct_fuse_records.items()):
            mpath = Path(rec["model_path"])
            if not mpath.is_file():
                self.direct_fuse_records.pop(mid, None)
                continue
            if mid in sections:
                continue
            m_entry = meta.get(mid) or {}
            opts = dict(presets.get("*", {}))
            for key in list(m_entry.get("aliases") or []) + [PurePosixPath(mid).name, mid]:
                if key in presets:
                    opts.update(presets[key])
            opts.pop("url", None)
            opts.pop("hf", None)
            opts.pop("mmproj", None)
            opts["model"] = str(mpath)
            opts["mmap"] = "0"
            if rec.get("mmproj_path") and Path(rec["mmproj_path"]).is_file():
                opts["mmproj"] = rec["mmproj_path"]
            sections[mid] = opts

        return sections

    def _write_models_ini(self):
        sections = self._build_staged_sections()
        text = model_sources.format_models_ini({}, sections)
        tmp = self.models_ini_path.with_suffix(".ini.tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(tmp, self.models_ini_path)
        self.registered_ids = set(sections.keys())
        return sections

    def _llama_cmd(self, has_sections):
        cmd = [
            self.args.llama_bin,
            "--host", "127.0.0.1",
            "--port", str(self.args.backend_port),
            "--models-max", str(self.args.models_max),
            "-c", str(self.args.context),
            "-ngl", str(self.args.gpu_layers),
            "-np", str(self.args.parallel),
        ]
        if has_sections:
            cmd += ["--models-preset", str(self.models_ini_path)]
        else:
            cmd += ["--models-dir", str(self.manager.vm_models)]
        if self.args.flash_attn:
            cmd += ["--flash-attn", self.args.flash_attn]
        if self.args.kv_cache_k:
            cmd += ["-ctk", self.args.kv_cache_k]
        if self.args.kv_cache_v:
            cmd += ["-ctv", self.args.kv_cache_v]
        if self.args.jinja == "1":
            cmd.append("--jinja")
        if self.args.reasoning_format:
            cmd += ["--reasoning-format", self.args.reasoning_format]
        if self.args.extra_args:
            cmd += shlex.split(self.args.extra_args)
        return cmd

    def start_backend(self):
        with self.lock:
            sections = self._write_models_ini()
            cmd = self._llama_cmd(bool(sections))
            env = dict(os.environ)
            bin_dir = str(Path(self.args.llama_bin).resolve().parent)
            env["LD_LIBRARY_PATH"] = f"{bin_dir}:{env.get('LD_LIBRARY_PATH', '')}".rstrip(":")
            self.proc = subprocess.Popen(cmd, env=env, start_new_session=True)
        self._wait_backend_ready(timeout=60.0)

    def _stop_backend_locked(self):
        if not self.proc:
            return
        proc = self.proc
        self.proc = None
        if proc.poll() is None:
            try:
                os.killpg(proc.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                proc.wait(timeout=5)

    def reload_backend(self):
        with self.cond:
            self.reloading = True
            while self.active_requests > 0 and not self.stopping:
                self.cond.wait(timeout=0.5)
            if self.stopping:
                self.reloading = False
                return
            self._stop_backend_locked()
            sections = self._write_models_ini()
            cmd = self._llama_cmd(bool(sections))
            env = dict(os.environ)
            bin_dir = str(Path(self.args.llama_bin).resolve().parent)
            env["LD_LIBRARY_PATH"] = f"{bin_dir}:{env.get('LD_LIBRARY_PATH', '')}".rstrip(":")
            self.proc = subprocess.Popen(cmd, env=env, start_new_session=True)
        try:
            self._wait_backend_ready(timeout=60.0)
        finally:
            with self.cond:
                self.reloading = False
                self.cond.notify_all()

    def shutdown(self):
        with self.cond:
            self.stopping = True
            self._stop_backend_locked()
            self.cond.notify_all()

    def _wait_backend_ready(self, timeout=60.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            with self.lock:
                if self.stopping:
                    return False
                if self.proc and self.proc.poll() is not None:
                    raise RuntimeError(f"llama-server exited unexpectedly (code {self.proc.returncode})")
            ok, _, _ = self.backend_json("GET", "/health", timeout=3.0)
            if ok:
                return True
            time.sleep(0.2)
        raise RuntimeError("Timed out waiting for internal llama-server /health")

    def ensure_backend_alive(self):
        with self.lock:
            if self.stopping or self.reloading:
                return True
            alive = self.proc is not None and self.proc.poll() is None
        if not alive:
            print("[gateway] internal llama-server exited; restarting...", flush=True)
            self.reload_backend()
        return True

    def backend_json(self, method, path, payload=None, timeout=30.0):
        body = json.dumps(payload).encode("utf-8") if payload is not None else None
        headers = {"Content-Type": "application/json"} if body is not None else {}
        conn = http.client.HTTPConnection("127.0.0.1", self.args.backend_port, timeout=timeout)
        try:
            conn.request(method, path, body=body, headers=headers)
            resp = conn.getresponse()
            raw = resp.read()
            status = resp.status
            try:
                data = json.loads(raw or b"{}")
            except ValueError:
                data = {}
            return (200 <= status < 300), status, data
        except OSError:
            return False, 503, {}
        finally:
            conn.close()

    def preload_initial_model(self, model_id):
        if not model_id:
            return
        print(f"[gateway] Preloading model into VRAM: {model_id}", flush=True)
        ok, status, data = self.backend_json("POST", "/models/load", {"model": model_id}, timeout=600.0)
        if not ok:
            print(f"[gateway] Preload notice (HTTP {status}): {data}", flush=True)

    def unload_all_backend_models(self):
        ok, _, data = self.backend_json("GET", "/models", timeout=10.0)
        if not ok:
            return
        items = data.get("data") or data.get("models") or []
        for item in items:
            if not isinstance(item, dict):
                continue
            mid = item.get("id") or item.get("name") or ""
            st = item.get("status")
            val = st.get("value") if isinstance(st, dict) else st
            if mid and val in {"loaded", "loading"}:
                self.backend_json("POST", "/models/unload", {"model": mid}, timeout=30.0)

    def merged_models_payload(self):
        self.ensure_backend_alive()
        _, _, backend_data = self.backend_json("GET", "/models", timeout=10.0)
        backend_items = {}
        for item in (backend_data.get("data") or backend_data.get("models") or []):
            if isinstance(item, dict):
                mid = item.get("id") or item.get("name")
                if mid:
                    backend_items[mid] = item

        discovered = self.manager.discover_models()
        all_ids = sorted(set(backend_items.keys()) | set(discovered.keys()))
        now_ts = int(time.time())
        data_list = []
        models_list = []

        for mid in all_ids:
            b_item = backend_items.get(mid) or {}
            d_item = discovered.get(mid) or {}
            st = b_item.get("status")
            status_obj = st if isinstance(st, dict) else {"value": st if isinstance(st, str) else "unloaded"}
            if "value" not in status_obj:
                status_obj["value"] = "unloaded"

            where = "vm" if (mid in self.registered_ids or d_item.get("on_vm")) else (
                "drive" if d_item.get("on_drive") else "catalog"
            )
            entry = {
                "id": mid,
                "object": "model",
                "created": b_item.get("created", now_ts),
                "owned_by": b_item.get("owned_by", "colab-llm-server"),
                "status": status_obj,
                "in_cache": bool(mid in self.registered_ids or d_item.get("on_vm")),
                "location": where,
                "size": d_item.get("size", 0),
            }
            if b_item.get(" args") or b_item.get("args"):
                entry["args"] = b_item.get("args", [])
            data_list.append(entry)
            models_list.append({
                "name": mid,
                "model": mid,
                "id": mid,
                "status": status_obj,
                "in_cache": entry["in_cache"],
                "location": where,
                "size": entry["size"],
            })

        return {"object": "list", "data": data_list, "models": models_list}

    def _model_lock(self, key):
        with self.lock:
            lk = self.model_locks.get(key)
            if lk is None:
                lk = threading.Lock()
                self.model_locks[key] = lk
            return lk

    def resolve_and_stage(self, requested_model):
        """クライアントの指定した model 名を解決し、未取得なら取得して Router に登録された ID を返す。"""
        req = (requested_model or "").strip()
        if not req:
            # model 省略時は、現在 loaded のモデルが 1 つあればそれを使う
            payload = self.merged_models_payload()
            loaded = [m["id"] for m in payload["data"] if (m.get("status") or {}).get("value") == "loaded"]
            if len(loaded) == 1:
                return loaded[0]
            if len(self.registered_ids) == 1:
                return next(iter(self.registered_ids))
            return req

        # すでに登録済みの ID（または記録済みエイリアス）と一致するか調べる
        with self.lock:
            reg = set(self.registered_ids)
        cid = model_sources.canonical_model_id(req)
        meta = model_sources.read_model_meta(self.state_dir)
        alias_hit = ""
        for staged_id, m_entry in meta.items():
            if staged_id in reg and cid in (m_entry.get("aliases") or []):
                alias_hit = staged_id
                break

        candidate_reg = ""
        if req in reg:
            candidate_reg = req
        elif cid in reg:
            candidate_reg = cid
        elif alias_hit:
            candidate_reg = alias_hit
        else:
            base_matches = [r for r in reg if PurePosixPath(r).name.lower() == PurePosixPath(cid).name.lower()]
            if len(base_matches) == 1:
                candidate_reg = base_matches[0]

        if candidate_reg:
            # 後から外部 mmproj が設定された場合は、未取得の mmproj も揃える
            presets = model_sources.read_presets_ini(*self.manager.preset_files)
            catalog = model_sources.read_catalog_files(*self.manager.catalog_files)
            mm_cfg = self._configured_mmproj_spec(candidate_reg, presets, catalog, meta.get(candidate_reg) or {})
            sections = self._build_staged_sections()
            if not (mm_cfg and mm_cfg.lower() != "none" and not (sections.get(candidate_reg) or {}).get("mmproj")):
                return self._touch_and_verify(candidate_reg)

        # 未ステージのモデルを取得して models.ini を更新する
        matched_id = self.manager.match_discovered_id(req) or cid
        with self._model_lock(matched_id):
            with self.lock:
                if matched_id in self.registered_ids:
                    return self._touch_and_verify(matched_id)
                self.staging_count += 1
            try:
                print(f"[gateway] Staging model '{req}' onto runtime...", flush=True)
                res = self.manager.ensure_model(
                    spec=matched_id if self.manager.match_discovered_id(req) else req,
                    before_evict=self.unload_all_backend_models,
                )
                final_id = res["id"]
                with self.lock:
                    if res.get("direct_fuse"):
                        self.direct_fuse_records[final_id] = res
                    else:
                        self.direct_fuse_records.pop(final_id, None)
                self.reload_backend()
                return final_id
            finally:
                with self.lock:
                    self.staging_count = max(0, self.staging_count - 1)

    def _touch_and_verify(self, mid):
        sections = self._build_staged_sections()
        if mid not in sections:
            # ファイルが消えていた場合は再ステージへ回す
            with self.lock:
                self.registered_ids.discard(mid)
            return self.resolve_and_stage(mid)
        mpath = Path(sections[mid]["model"])
        if mpath.is_file() and str(mpath).startswith(str(self.manager.vm_models)):
            try:
                os.utime(mpath, None)
            except OSError:
                pass
        return mid

    def begin_proxy(self):
        with self.cond:
            while self.reloading and not self.stopping:
                self.cond.wait(timeout=0.2)
            self.active_requests += 1

    def end_proxy(self):
        with self.cond:
            self.active_requests = max(0, self.active_requests - 1)
            if self.active_requests == 0:
                self.cond.notify_all()


class GatewayHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    supervisor: RouterSupervisor = None

    def log_message(self, fmt, *args):
        pass

    def _send_json(self, status, payload):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)
        self.wfile.flush()

    def _read_body(self):
        te = (self.headers.get("Transfer-Encoding") or "").lower()
        if "chunked" in te:
            chunks = []
            while True:
                line = self.rfile.readline(65536)
                if not line:
                    break
                size_str = line.split(b";", 1)[0].strip()
                if not size_str:
                    continue
                size = int(size_str, 16)
                if size == 0:
                    self.rfile.readline(65536)
                    break
                chunks.append(self.rfile.read(size))
                self.rfile.read(2)
            return b"".join(chunks)
        length = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(length) if length > 0 else b""

    def _handle(self, method):
        sup = self.supervisor
        path_only = self.path.split("?", 1)[0]

        if method == "GET" and path_only == "/health":
            with sup.lock:
                busy = sup.staging_count > 0 or sup.reloading
            if busy:
                self._send_json(200, {"status": "ok", "state": "staging"})
                return
            sup.ensure_backend_alive()
            self._proxy(method, b"")
            return

        if method != "OPTIONS" and not sup.check_auth(self.headers):
            self._send_json(401, {"error": {"message": "Invalid or missing API key", "type": "authentication_error"}})
            return

        if method == "GET" and path_only in {"/v1/models", "/models"}:
            try:
                payload = sup.merged_models_payload()
                self._send_json(200, payload)
            except Exception as err:
                self._send_json(500, {"error": {"message": str(err), "type": "server_error"}})
            return

        body = self._read_body() if method in {"POST", "PUT", "PATCH"} else b""

        if method == "POST" and path_only in INTERCEPT_POST_PATHS and body:
            ctype = (self.headers.get("Content-Type") or "").lower()
            if "application/json" in ctype or body.lstrip().startswith(b"{"):
                try:
                    data = json.loads(body.decode("utf-8"))
                except ValueError:
                    data = None
                if isinstance(data, dict):
                    try:
                        resolved_id = sup.resolve_and_stage(str(data.get("model") or ""))
                        if resolved_id and data.get("model") != resolved_id:
                            data["model"] = resolved_id
                            body = json.dumps(data, ensure_ascii=False).encode("utf-8")
                    except model_fetch.Failure as err:
                        self._send_json(404, {"error": {"message": str(err), "type": "invalid_request_error"}})
                        return
                    except Exception as err:
                        self._send_json(500, {"error": {"message": str(err), "type": "server_error"}})
                        return

        sup.ensure_backend_alive()
        self._proxy(method, body)

    def _proxy(self, method, body):
        sup = self.supervisor
        sup.begin_proxy()
        conn = None
        try:
            conn = http.client.HTTPConnection("127.0.0.1", sup.args.backend_port, timeout=1800)
            fwd_headers = {}
            for k, v in self.headers.items():
                lk = k.lower()
                if lk in HOP_BY_HOP_HEADERS or lk in {"host", "content-length", "authorization", "x-api-key"}:
                    continue
                fwd_headers[k] = v
            fwd_headers["Host"] = f"127.0.0.1:{sup.args.backend_port}"
            if body:
                fwd_headers["Content-Length"] = str(len(body))
            conn.request(method, self.path, body=body if body else None, headers=fwd_headers)
            resp = conn.getresponse()

            self.send_response(resp.status)
            upstream_cl = resp.getheader("Content-Length")
            for k, v in resp.getheaders():
                if k.lower() in HOP_BY_HOP_HEADERS or k.lower() == "content-length":
                    continue
                self.send_header(k, v)

            if method == "HEAD":
                if upstream_cl is not None:
                    self.send_header("Content-Length", upstream_cl)
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.flush()
                return

            if upstream_cl is not None:
                self.send_header("Content-Length", upstream_cl)
                self.send_header("Connection", "close")
                self.end_headers()
                while True:
                    chunk = resp.read(65536)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    self.wfile.flush()
            else:
                self.send_header("Transfer-Encoding", "chunked")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.flush()
                read_fn = getattr(resp, "read1", resp.read)
                while True:
                    chunk = read_fn(16384)
                    if not chunk:
                        break
                    self.wfile.write(f"{len(chunk):x}\r\n".encode("ascii") + chunk + b"\r\n")
                    self.wfile.flush()
                self.wfile.write(b"0\r\n\r\n")
                self.wfile.flush()
        except BrokenPipeError:
            pass
        except ConnectionResetError:
            pass
        except OSError as err:
            try:
                self._send_json(502, {"error": {"message": f"Backend connection error: {err}", "type": "server_error"}})
            except OSError:
                pass
        finally:
            if conn is not None:
                conn.close()
            sup.end_proxy()

    def do_GET(self):
        self._handle("GET")

    def do_POST(self):
        self._handle("POST")

    def do_HEAD(self):
        self._handle("HEAD")

    def do_OPTIONS(self):
        self._handle("OPTIONS")

    def do_DELETE(self):
        self._handle("DELETE")

    def do_PUT(self):
        self._handle("PUT")


class ReusableThreadingHTTPServer(http.server.ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--backend-port", type=int, required=True)
    parser.add_argument("--llama-bin", required=True)
    parser.add_argument("--models", required=True)
    parser.add_argument("--drive-models", default="")
    parser.add_argument("--drive-folder", default="colab-llm-server")
    parser.add_argument("--state", required=True)
    parser.add_argument("--use-drive-api", default="1")
    parser.add_argument("--model-source", default="drive")
    parser.add_argument("--cache-drive", default="0")
    parser.add_argument("--auto-clean", default="1")
    parser.add_argument("--catalog", action="append", default=[])
    parser.add_argument("--preset", action="append", default=[])
    parser.add_argument("--preload-id", default="")
    parser.add_argument("--preload-json", default="")
    parser.add_argument("--models-max", type=int, default=1)
    parser.add_argument("--context", type=int, default=16384)
    parser.add_argument("--gpu-layers", default="999")
    parser.add_argument("--parallel", type=int, default=1)
    parser.add_argument("--flash-attn", default="on")
    parser.add_argument("--kv-cache-k", default="f16")
    parser.add_argument("--kv-cache-v", default="f16")
    parser.add_argument("--jinja", default="1")
    parser.add_argument("--reasoning-format", default="")
    parser.add_argument("--extra-args", default="")
    args = parser.parse_args()

    manager = model_fetch.ModelManager(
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
        show_progress=True,
    )

    sup = RouterSupervisor(args, manager)
    sup.start_backend()
    if args.preload_id:
        sup.preload_initial_model(args.preload_id)

    GatewayHandler.supervisor = sup
    httpd = ReusableThreadingHTTPServer((args.host, args.port), GatewayHandler)

    def stop_all(*_):
        threading.Thread(target=httpd.shutdown, daemon=True).start()
        sup.shutdown()

    signal.signal(signal.SIGINT, stop_all)
    signal.signal(signal.SIGTERM, stop_all)

    print(f"[gateway] Router gateway listening on http://{args.host}:{args.port} -> llama-server :{args.backend_port}", flush=True)
    try:
        httpd.serve_forever()
    finally:
        httpd.server_close()
        sup.shutdown()
    return 0


if __name__ == "__main__":
    sys.exit(main())
