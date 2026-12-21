"""Colab VM 上で動く Router モード用オンデマンド取得ゲートウェイ。

手元から SSH トンネルで届く 127.0.0.1:REMOTE_PORT で待ち受け、背後の llama-server (127.0.0.1:BACKEND_PORT) へ中継する。
  - GET /v1/models, GET /models:
      VM 上のモデル + Google Drive 上の GGUF + カタログ/台帳のモデルを安定した同一 ID で統合して返す。
  - GET /models/sse:
      内蔵 WebUI のステータス監視用 SSE ストリームをゲートウェイ側で統合配信し、バックエンド再読込や再起動を一切ブロックしない。
  - POST /models/load:
      未取得モデルの場合は HTTP 応答をブロックせず即座に {"success": true} を返し、バックグラウンドで
      「高速ダウンロード -> models.ini 無停止再読込 (GET /models?reload=1) -> llama-server への VRAM ロード」まで一気通貫で進める。
  - POST /v1/chat/completions, /v1/completions, /v1/embeddings, /v1/messages 等:
      未取得モデルの場合は取得・登録完了まで待機してからリクエストを中継し、応答をストリーミング返却する。
  - POST /internal/refresh:
      model-download.sh 等で後からモデルが追加された際に、再起動なしでゲートウェイへ反映する。
"""

import argparse
import hmac
import http.client
import http.server
import json
import os
from pathlib import Path, PurePosixPath
import queue
import shlex
import signal
import subprocess
import sys
import threading
import time

import model_fetch
import model_sources

SYNC_STAGE_POST_PATHS = {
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
}

NON_BLOCKING_STREAM_GET_PATHS = {
    "/models/sse",
    "/tools/tasks/events",
    "/v1/stream",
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


class SseHub:
    """内蔵 WebUI の GET /models/sse 購読クライアントを管理し、ゲートウェイと llama-server のイベントを統合配信する。"""

    def __init__(self):
        self.lock = threading.Lock()
        self.clients = set()

    def subscribe(self):
        q = queue.Queue(maxsize=256)
        with self.lock:
            self.clients.add(q)
        return q

    def unsubscribe(self, q):
        with self.lock:
            self.clients.discard(q)

    @staticmethod
    def encode_event(event_obj):
        return ("data: " + json.dumps(event_obj, ensure_ascii=False) + "\n\n").encode("utf-8")

    def broadcast(self, event_obj):
        raw = self.encode_event(event_obj)
        with self.lock:
            targets = list(self.clients)
        for q in targets:
            try:
                q.put_nowait(raw)
            except queue.Full:
                try:
                    q.get_nowait()
                    q.put_nowait(raw)
                except (queue.Empty, queue.Full):
                    pass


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
        self.lookup_to_section = {}
        self.direct_fuse_records = {}
        self.model_locks = {}
        self.async_states = {}
        self.async_threads = {}
        self.alias_mirrors = {}
        self.sse_seen_loaded = set()
        self.sse_hub = SseHub()
        self._sse_thread_started = False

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

    def _configured_mmproj_spec(self, keys, presets, catalog):
        for key in keys:
            if key in presets and presets[key].get("mmproj"):
                return presets[key]["mmproj"]
            if key in catalog and catalog[key].get("mmproj"):
                return catalog[key]["mmproj"]
        return ""

    def _global_preset_opts(self, presets):
        opts = {
            "ctx-size": str(self.args.context),
            "n-gpu-layers": str(self.args.gpu_layers),
            "parallel": str(self.args.parallel),
        }
        if self.args.flash_attn:
            opts["flash-attn"] = self.args.flash_attn
        if self.args.kv_cache_k:
            opts["cache-type-k"] = self.args.kv_cache_k
        if self.args.kv_cache_v:
            opts["cache-type-v"] = self.args.kv_cache_v
        if self.args.jinja == "1":
            opts["jinja"] = "true"
        if self.args.reasoning_format:
            opts["reasoning-format"] = self.args.reasoning_format
        opts.update(presets.get("*", {}))
        return opts

    def _build_staged_sections(self):
        presets = model_sources.read_presets_ini(*self.manager.preset_files)
        catalog = model_sources.read_catalog_files(*self.manager.catalog_files)
        meta = model_sources.read_model_meta(self.state_dir)
        vm_files = self.manager.scan_local_tree(self.manager.vm_models)
        vm_groups = model_sources.group_gguf_files(vm_files)
        source_to_cat = {item["source"]: cid for cid, item in catalog.items() if item.get("source")}

        sections = {}
        lookup = {}
        basename_hits = {}

        def register_lookup(alias, target_sec):
            if not alias:
                return
            lookup[alias] = target_sec
            lookup[alias.lower()] = target_sec
            bname = PurePosixPath(alias).name.lower()
            basename_hits.setdefault(bname, set()).add(target_sec)

        for file_id, g in vm_groups.items():
            if not g["complete"]:
                continue
            m_entry = meta.get(file_id) or {}
            pref = m_entry.get("preferred_id") or ""
            if not pref and m_entry.get("source") in source_to_cat:
                pref = source_to_cat[m_entry["source"]]
            sec_id = pref or file_id

            candidate_keys = list(dict.fromkeys(
                list(m_entry.get("aliases") or [])
                + [PurePosixPath(file_id).name, PurePosixPath(sec_id).name, file_id, sec_id]
            ))
            opts = {}
            for key in candidate_keys:
                if key in presets:
                    opts.update(presets[key])
            opts.pop("url", None)
            opts.pop("hf", None)
            opts["model"] = str(self.manager.vm_models / g["primary"])

            mm_cfg = opts.pop("mmproj", "") or self._configured_mmproj_spec(candidate_keys, presets, catalog)
            mm_resolved = ""
            if mm_cfg.lower() != "none":
                if m_entry.get("mmproj_rel") and (self.manager.vm_models / m_entry["mmproj_rel"]).is_file():
                    mm_resolved = str(self.manager.vm_models / m_entry["mmproj_rel"])
                elif m_entry.get("mmproj_path") and Path(m_entry["mmproj_path"]).is_file():
                    mm_resolved = m_entry["mmproj_path"]
                elif mm_cfg and not mm_cfg.startswith(("hf:", "https://", "http://")):
                    rel_mm = mm_cfg.removeprefix("drive:").strip("/")
                    if not rel_mm.lower().endswith(".gguf"):
                        rel_mm += ".gguf"
                    if mm_cfg.startswith("/") and Path(mm_cfg).is_file():
                        mm_resolved = mm_cfg
                    elif (self.manager.vm_models / rel_mm).is_file():
                        mm_resolved = str(self.manager.vm_models / rel_mm)
                elif not mm_cfg and g.get("mmproj") and (self.manager.vm_models / g["mmproj"]).is_file():
                    mm_resolved = str(self.manager.vm_models / g["mmproj"])
            if mm_resolved:
                opts["mmproj"] = mm_resolved

            sections[sec_id] = opts
            for k in candidate_keys:
                register_lookup(k, sec_id)

        for sec_id, rec in list(self.direct_fuse_records.items()):
            mpath = Path(rec["model_path"])
            if not mpath.is_file():
                self.direct_fuse_records.pop(sec_id, None)
                continue
            if sec_id in sections:
                continue
            file_id = rec.get("file_id") or sec_id
            m_entry = meta.get(file_id) or {}
            candidate_keys = list(dict.fromkeys(
                list(m_entry.get("aliases") or []) + [PurePosixPath(sec_id).name, file_id, sec_id]
            ))
            opts = {}
            for key in candidate_keys:
                if key in presets:
                    opts.update(presets[key])
            opts.pop("url", None)
            opts.pop("hf", None)
            opts.pop("mmproj", None)
            opts["model"] = str(mpath)
            opts["mmap"] = "0"
            if rec.get("mmproj_path") and Path(rec["mmproj_path"]).is_file():
                opts["mmproj"] = rec["mmproj_path"]
            sections[sec_id] = opts
            for k in candidate_keys:
                register_lookup(k, sec_id)

        for bname, targets in basename_hits.items():
            if len(targets) == 1:
                lookup.setdefault(bname, next(iter(targets)))

        return self._global_preset_opts(presets), sections, lookup

    def _write_models_ini(self):
        global_opts, sections, lookup = self._build_staged_sections()
        text = model_sources.format_models_ini(global_opts, sections)
        tmp = self.models_ini_path.with_suffix(".ini.tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(tmp, self.models_ini_path)
        self.registered_ids = set(sections.keys())
        self.lookup_to_section = lookup
        return sections

    def _llama_cmd(self):
        # 初期モデル 0 個の時点から常に --models-preset で起動し、GET /models?reload=1 による無停止再読込を有効化する
        cmd = [
            self.args.llama_bin,
            "--host", "127.0.0.1",
            "--port", str(self.args.backend_port),
            "--models-max", str(self.args.models_max),
            "--models-preset", str(self.models_ini_path),
        ]
        if self.args.jinja == "1":
            cmd.append("--jinja")
        if self.args.extra_args:
            cmd += shlex.split(self.args.extra_args)
        return cmd

    def _start_sse_bridge_once(self):
        with self.lock:
            if self._sse_thread_started:
                return
            self._sse_thread_started = True
        threading.Thread(target=self._backend_sse_loop, daemon=True).start()

    def _on_backend_sse_event(self, ev):
        if not isinstance(ev, dict):
            return
        self.sse_hub.broadcast(ev)
        ev_type = ev.get("event")
        mid = ev.get("model") or ""
        data = ev.get("data") if isinstance(ev.get("data"), dict) else {}
        st_val = data.get("status") or ""
        if ev_type in {"status_change", "model_status"} and mid:
            mirrors = []
            with self.lock:
                if st_val == "loaded":
                    self.sse_seen_loaded.add(mid)
                    self.async_states.pop(mid, None)
                    mirrors = sorted(self.alias_mirrors.pop(mid, ()))
                elif st_val in {"failed", "unloaded"}:
                    self.sse_seen_loaded.discard(mid)
                    if st_val == "failed" or (data.get("exit_code") or 0) != 0:
                        self.async_states.pop(mid, None)
                        mirrors = sorted(self.alias_mirrors.pop(mid, ()))
                    else:
                        mirrors = sorted(self.alias_mirrors.get(mid, ()))
                else:
                    mirrors = sorted(self.alias_mirrors.get(mid, ()))
            for alias_id in mirrors:
                if alias_id and alias_id != mid:
                    mirrored = dict(ev)
                    mirrored["model"] = alias_id
                    self.sse_hub.broadcast(mirrored)

    def _backend_sse_loop(self):
        while True:
            with self.lock:
                if self.stopping:
                    return
                alive = self.proc is not None and self.proc.poll() is None
            if not alive:
                time.sleep(0.2)
                continue
            conn = None
            try:
                conn = http.client.HTTPConnection("127.0.0.1", self.args.backend_port, timeout=None)
                conn.request("GET", "/models/sse", headers={"Accept": "text/event-stream"})
                resp = conn.getresponse()
                if resp.status != 200:
                    resp.read()
                    time.sleep(1.0)
                    continue
                while True:
                    with self.lock:
                        if self.stopping:
                            break
                    raw_line = resp.fp.readline()
                    if not raw_line:
                        break
                    line = raw_line.decode("utf-8", errors="replace").strip()
                    if not line.startswith("data:"):
                        continue
                    payload_txt = line[5:].strip()
                    if not payload_txt:
                        continue
                    try:
                        ev = json.loads(payload_txt)
                    except ValueError:
                        continue
                    self._on_backend_sse_event(ev)
            except OSError:
                pass
            finally:
                if conn is not None:
                    try:
                        conn.close()
                    except OSError:
                        pass
            time.sleep(0.25)

    def initial_sse_snapshot(self):
        """SSE 接続直後のクライアントへ現在進行中・ロード済みモデルの状態を通知し、subscribe と load の競合を防ぐ。"""
        events = []
        try:
            payload = self.merged_models_payload()
        except Exception:
            return events
        for item in (payload.get("data") or []):
            mid = item.get("id")
            st = item.get("status") or {}
            val = st.get("value")
            if not mid:
                continue
            if val in {"loading", "loaded"}:
                events.append({"model": mid, "event": "model_status", "data": {"status": val}})
            elif st.get("failed"):
                events.append({"model": mid, "event": "status_change", "data": {"status": "failed", "exit_code": 1}})
        return events

    def start_backend(self):
        with self.lock:
            self._write_models_ini()
            cmd = self._llama_cmd()
            env = dict(os.environ)
            bin_dir = str(Path(self.args.llama_bin).resolve().parent)
            env["LD_LIBRARY_PATH"] = f"{bin_dir}:{env.get('LD_LIBRARY_PATH', '')}".rstrip(":")
            self.proc = subprocess.Popen(cmd, env=env, start_new_session=True)
        self._wait_backend_ready(timeout=60.0)
        self._start_sse_bridge_once()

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
            self._write_models_ini()
            cmd = self._llama_cmd()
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

    def sync_backend_models(self):
        """models.ini を更新し、GET /models?reload=1 で llama-server を無停止ホットリロードする。"""
        with self.lock:
            if self.stopping:
                return
            sections = self._write_models_ini()
            want_ids = set(sections.keys())
            alive = self.proc is not None and self.proc.poll() is None

        if alive:
            ok, _, data = self.backend_json("GET", "/models?reload=1", timeout=30.0)
            if ok:
                got_ids = {
                    (item.get("id") or item.get("name"))
                    for item in (data.get("data") or data.get("models") or [])
                    if isinstance(item, dict)
                }
                if want_ids.issubset(got_ids):
                    self.sse_hub.broadcast({"model": "*", "event": "models_reload", "data": {}})
                    return

        self.reload_backend()
        self.sse_hub.broadcast({"model": "*", "event": "models_reload", "data": {}})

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

    def find_registered_section(self, requested_model):
        req = (requested_model or "").strip()
        if not req:
            return ""
        cid = model_sources.canonical_model_id(req)
        with self.lock:
            if req in self.registered_ids:
                return req
            if cid in self.registered_ids:
                return cid
            for key in (req, cid, req.lower(), cid.lower(), PurePosixPath(cid).name.lower()):
                hit = self.lookup_to_section.get(key)
                if hit and hit in self.registered_ids:
                    return hit
        return ""

    def find_backend_native_model(self, requested_model):
        """llama-server 内蔵 WebUI の HF ダウンローダー (~/.cache/llama.cpp) 等で直接取得されたモデルを照合する。"""
        req = (requested_model or "").strip()
        if not req:
            return ""
        ok, _, data = self.backend_json("GET", "/models", timeout=5.0)
        if not ok:
            return ""
        req_low = req.lower()
        for item in (data.get("data") or data.get("models") or []):
            if not isinstance(item, dict):
                continue
            mid = item.get("id") or item.get("name") or ""
            if not mid:
                continue
            st = item.get("status")
            val = st.get("value") if isinstance(st, dict) else st
            if val in {"downloading", "incomplete"}:
                continue
            aliases = item.get("aliases") or []
            if req == mid or req_low == mid.lower() or req in aliases or any(req_low == str(a).lower() for a in aliases):
                return mid
        return ""

    def _needs_mmproj_fetch(self, sec_id):
        presets = model_sources.read_presets_ini(*self.manager.preset_files)
        catalog = model_sources.read_catalog_files(*self.manager.catalog_files)
        _, sections, _ = self._build_staged_sections()
        mm_cfg = self._configured_mmproj_spec([sec_id, PurePosixPath(sec_id).name], presets, catalog)
        return bool(mm_cfg and mm_cfg.lower() != "none" and not (sections.get(sec_id) or {}).get("mmproj"))

    def preload_initial_model(self, model_id):
        if not model_id:
            return
        sec_id = self.find_registered_section(model_id) or model_id
        print(f"[gateway] Preloading model into VRAM: {sec_id}", flush=True)
        ok, status, data = self.backend_json("POST", "/models/load", {"model": sec_id}, timeout=600.0)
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
                self.backend_json("POST", "/models/unload?wait=1", {"model": mid}, timeout=30.0)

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
        with self.lock:
            reg_snapshot = set(self.registered_ids)
            async_snapshot = dict(self.async_states)

        all_ids = sorted(set(backend_items.keys()) | set(discovered.keys()) | set(async_snapshot.keys()))
        now_ts = int(time.time())
        data_list = []
        models_list = []

        for mid in all_ids:
            b_item = backend_items.get(mid) or {}
            d_item = discovered.get(mid) or {}
            st = b_item.get("status")
            status_obj = dict(st) if isinstance(st, dict) else {"value": st if isinstance(st, str) else "unloaded"}
            if "value" not in status_obj:
                status_obj["value"] = "unloaded"

            a_state = async_snapshot.get(mid)
            if a_state:
                if a_state.get("value") == "loading" and status_obj.get("value") not in {"loaded", "loading"}:
                    status_obj["value"] = "loading"
                    status_obj.pop("failed", None)
                    status_obj.pop("error", None)
                elif a_state.get("failed") and status_obj.get("value") == "unloaded":
                    status_obj.update(a_state)
                elif status_obj.get("value") == "loaded":
                    with self.lock:
                        self.async_states.pop(mid, None)

            in_cache = bool(mid in reg_snapshot or mid in backend_items or d_item.get("on_vm"))
            where = "vm" if in_cache else ("drive" if d_item.get("on_drive") else "catalog")
            entry = dict(b_item)
            entry.update({
                "id": mid,
                "object": b_item.get("object", "model"),
                "created": b_item.get("created", now_ts),
                "owned_by": b_item.get("owned_by", "colab-llm-server"),
                "status": status_obj,
                "in_cache": in_cache,
                "location": where,
            })
            if not entry.get("size"):
                entry["size"] = d_item.get("size", 0)
            entry.setdefault("aliases", [])
            entry.setdefault("tags", [])
            data_list.append(entry)

            models_list.append({
                "name": mid,
                "model": mid,
                "id": mid,
                "status": status_obj,
                "in_cache": in_cache,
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

    def resolve_and_stage(self, requested_model, keep_loading_state=False):
        """クライアントの指定した model 名を解決し、未取得・未登録なら取得して Router に登録された ID を返す。"""
        req = (requested_model or "").strip()
        if not req:
            payload = self.merged_models_payload()
            loaded = [m["id"] for m in payload["data"] if (m.get("status") or {}).get("value") == "loaded"]
            if len(loaded) == 1:
                return loaded[0]
            if len(self.registered_ids) == 1:
                return next(iter(self.registered_ids))
            return req

        existing_sec = self.find_registered_section(req)
        if existing_sec and not self._needs_mmproj_fetch(existing_sec):
            return self._touch_and_verify(existing_sec)

        discovered_id = self.manager.match_discovered_id(req)
        if not discovered_id:
            native_id = self.find_backend_native_model(req)
            if native_id:
                return native_id

        matched_id = discovered_id or model_sources.canonical_model_id(req)
        with self._model_lock(matched_id):
            existing_sec = self.find_registered_section(req)
            if existing_sec and not self._needs_mmproj_fetch(existing_sec):
                return self._touch_and_verify(existing_sec)
            if not discovered_id:
                native_id = self.find_backend_native_model(req)
                if native_id:
                    return native_id

            with self.lock:
                self.staging_count += 1
                self.async_states[matched_id] = {"value": "loading"}
            self.sse_hub.broadcast({"model": matched_id, "event": "model_status", "data": {"status": "loading"}})
            try:
                print(f"[gateway] Staging model '{req}' onto runtime...", flush=True)
                res = self.manager.ensure_model(
                    spec=matched_id if discovered_id else req,
                    before_evict=self.unload_all_backend_models,
                )
                final_id = res["id"]
                with self.lock:
                    if res.get("direct_fuse"):
                        self.direct_fuse_records[final_id] = res
                    else:
                        self.direct_fuse_records.pop(final_id, None)
                    if keep_loading_state:
                        if final_id != matched_id:
                            self.async_states.pop(matched_id, None)
                        self.async_states[final_id] = {"value": "loading"}
                self.sync_backend_models()
                reg_final = self.find_registered_section(final_id) or final_id
                with self.lock:
                    if keep_loading_state:
                        if reg_final != final_id:
                            self.async_states.pop(final_id, None)
                        self.async_states[reg_final] = {"value": "loading"}
                    else:
                        self.async_states.pop(matched_id, None)
                        self.async_states.pop(final_id, None)
                return reg_final
            except Exception as err:
                with self.lock:
                    self.async_states[matched_id] = {"value": "unloaded", "failed": True, "error": str(err)}
                if not keep_loading_state:
                    self.sse_hub.broadcast({
                        "model": matched_id,
                        "event": "status_change",
                        "data": {"status": "failed", "exit_code": 1},
                    })
                raise
            finally:
                with self.lock:
                    self.staging_count = max(0, self.staging_count - 1)

    def _request_backend_load(self, model_id):
        self.ensure_backend_alive()
        ok, status, data = self.backend_json("POST", "/models/load", {"model": model_id}, timeout=600.0)
        if not ok:
            err_obj = data.get("error") if isinstance(data, dict) else None
            msg = err_obj.get("message") if isinstance(err_obj, dict) else str(err_obj or "")
            if "already running" in msg.lower():
                return True, 200, {"success": True}, ""
            return False, status, data, (msg or f"HTTP {status}")
        return True, status, (data if data else {"success": True}), ""

    def trigger_async_load(self, requested_model):
        """POST /models/load 用: 未取得・未登録ならバックグラウンドで「取得 -> Router 反映 -> VRAM ロード」を行い即応答する。"""
        req = (requested_model or "").strip()
        if not req:
            return 400, {"error": {"message": "Model name is required", "type": "invalid_request_error"}}

        existing_sec = self.find_registered_section(req)
        if existing_sec and not self._needs_mmproj_fetch(existing_sec):
            with self.lock:
                th = self.async_threads.get(existing_sec)
                if th and th.is_alive():
                    return 200, {"success": True}
                self.async_states.pop(existing_sec, None)
                if req != existing_sec:
                    self.alias_mirrors.setdefault(existing_sec, set()).add(req)
            ok, status, data, _ = self._request_backend_load(existing_sec)
            return status, (data if data else {"success": ok})

        discovered_id = self.manager.match_discovered_id(req)
        if not discovered_id:
            native_id = self.find_backend_native_model(req)
            if native_id:
                with self.lock:
                    if req != native_id:
                        self.alias_mirrors.setdefault(native_id, set()).add(req)
                ok, status, data, _ = self._request_backend_load(native_id)
                return status, (data if data else {"success": ok})

        if (
            not discovered_id
            and not req.startswith(("hf:", "https://", "http://", "drive:"))
            and not self.manager.drive_mounted()
            and not self.manager.drive_api.has_credentials()
        ):
            return 404, {"error": {"message": f"Model not found: {req}", "type": "invalid_request_error"}}

        target_id = discovered_id or model_sources.canonical_model_id(req)
        with self.lock:
            th = self.async_threads.get(target_id)
            if th and th.is_alive():
                return 200, {"success": True}
            self.async_states[target_id] = {"value": "loading"}
            worker = threading.Thread(target=self._bg_stage_and_load, args=(req, target_id), daemon=True)
            self.async_threads[target_id] = worker
            worker.start()
        self.sse_hub.broadcast({"model": target_id, "event": "model_status", "data": {"status": "loading"}})
        return 200, {"success": True}

    def _wait_backend_load_settled(self, final_id, target_id, timeout=600.0):
        """バックエンド側で loading -> loaded/failed に落ち着くまで見守り、SSE 非対応バックエンドでも確実に通知する。"""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            with self.lock:
                if self.stopping:
                    return
            ok, _, data = self.backend_json("GET", "/models", timeout=10.0)
            if ok:
                for item in (data.get("data") or data.get("models") or []):
                    if not isinstance(item, dict):
                        continue
                    mid = item.get("id") or item.get("name")
                    if mid != final_id:
                        continue
                    st = item.get("status")
                    st_dict = st if isinstance(st, dict) else {"value": st if isinstance(st, str) else "unloaded"}
                    val = st_dict.get("value") or "unloaded"
                    if val == "loaded":
                        need_emit = False
                        mirrors = []
                        with self.lock:
                            self.async_states.pop(target_id, None)
                            self.async_states.pop(final_id, None)
                            if final_id not in self.sse_seen_loaded:
                                self.sse_seen_loaded.add(final_id)
                                need_emit = True
                                mirrors = sorted(self.alias_mirrors.pop(final_id, ()))
                        if need_emit:
                            ev = {"model": final_id, "event": "status_change", "data": {"status": "loaded"}}
                            self.sse_hub.broadcast(ev)
                            for alias_id in set(mirrors) | ({target_id} if target_id != final_id else set()):
                                self.sse_hub.broadcast({"model": alias_id, "event": "status_change", "data": {"status": "loaded"}})
                        print(f"[gateway] Model '{final_id}' loaded into VRAM.", flush=True)
                        return
                    if val == "failed" or (val == "unloaded" and (st_dict.get("failed") or (st_dict.get("exit_code") or 0) != 0)):
                        raise RuntimeError(f"llama-server failed to load model '{final_id}'")
            time.sleep(0.3)

    def _bg_stage_and_load(self, req, target_id):
        final_id = target_id
        try:
            final_id = self.resolve_and_stage(req, keep_loading_state=True)
            with self.lock:
                self.sse_seen_loaded.discard(final_id)
                if final_id != target_id:
                    self.async_states.pop(target_id, None)
                    self.alias_mirrors.setdefault(final_id, set()).add(target_id)
                if req not in {final_id, target_id}:
                    self.alias_mirrors.setdefault(final_id, set()).add(req)
                self.async_states[final_id] = {"value": "loading"}
            print(f"[gateway] Loading staged model '{final_id}' into VRAM...", flush=True)
            ok, _, _, err_msg = self._request_backend_load(final_id)
            if not ok:
                raise RuntimeError(err_msg)
            self._wait_backend_load_settled(final_id, target_id)
        except Exception as err:
            print(f"[gateway] Failed to stage/load '{req}': {err}", flush=True)
            notify_ids = {final_id, target_id}
            with self.lock:
                self.async_states.pop(target_id, None)
                self.async_states[final_id] = {"value": "unloaded", "failed": True, "error": str(err)}
                notify_ids.update(self.alias_mirrors.pop(final_id, ()))
            for nid in notify_ids:
                if nid:
                    self.sse_hub.broadcast({
                        "model": nid,
                        "event": "status_change",
                        "data": {"status": "failed", "exit_code": 1},
                    })
        finally:
            with self.lock:
                self.async_threads.pop(target_id, None)

    def refresh_from_disk(self, load_spec=""):
        """model-download.sh 等でファイルやカタログが増えた際に再起動なしで反映する。"""
        if load_spec:
            status, payload = self.trigger_async_load(load_spec)
            return status, payload

        _, new_sections, _ = self._build_staged_sections()
        with self.lock:
            changed = set(new_sections.keys()) != self.registered_ids
        if not changed:
            return 200, {"refreshed": True, "reloaded": False}

        self.sync_backend_models()
        return 200, {"refreshed": True, "reloaded": True}

    def _touch_and_verify(self, sec_id):
        _, sections, _ = self._build_staged_sections()
        if sec_id not in sections:
            with self.lock:
                self.registered_ids.discard(sec_id)
            return self.resolve_and_stage(sec_id)
        mpath = Path(sections[sec_id]["model"])
        if mpath.is_file() and str(mpath).startswith(str(self.manager.vm_models)):
            try:
                os.utime(mpath, None)
            except OSError:
                pass
        return sec_id

    def begin_proxy(self, track_active=True):
        with self.cond:
            while self.reloading and not self.stopping:
                self.cond.wait(timeout=0.2)
            if track_active:
                self.active_requests += 1

    def end_proxy(self, track_active=True):
        if not track_active:
            return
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

    def _parse_json_body(self, body):
        if not body:
            return None
        ctype = (self.headers.get("Content-Type") or "").lower()
        if "application/json" in ctype or body.lstrip().startswith(b"{"):
            try:
                parsed = json.loads(body.decode("utf-8"))
                return parsed if isinstance(parsed, dict) else None
            except ValueError:
                return None
        return None

    def _handle_sse(self):
        sup = self.supervisor
        sub_q = sup.sse_hub.subscribe()
        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("X-Accel-Buffering", "no")
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(b": connected\n\n")
            for ev in sup.initial_sse_snapshot():
                self.wfile.write(SseHub.encode_event(ev))
            self.wfile.flush()

            while not sup.stopping:
                try:
                    raw = sub_q.get(timeout=15.0)
                    self.wfile.write(raw)
                    self.wfile.flush()
                except queue.Empty:
                    self.wfile.write(b": keepalive\n\n")
                    self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            sup.sse_hub.unsubscribe(sub_q)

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

        if method == "GET" and path_only == "/models/sse":
            self._handle_sse()
            return

        if method == "GET" and path_only in {"/v1/models", "/models"}:
            try:
                if "reload=" in self.path:
                    sup.sync_backend_models()
                payload = sup.merged_models_payload()
                self._send_json(200, payload)
            except Exception as err:
                self._send_json(500, {"error": {"message": str(err), "type": "server_error"}})
            return

        body = self._read_body() if method in {"POST", "PUT", "PATCH"} else b""

        if method == "POST" and path_only == "/internal/refresh":
            data = self._parse_json_body(body) or {}
            status, payload = sup.refresh_from_disk(load_spec=str(data.get("load") or ""))
            self._send_json(status, payload)
            return

        if method == "POST" and path_only == "/models/load":
            data = self._parse_json_body(body)
            if data is not None:
                status, payload = sup.trigger_async_load(str(data.get("model") or ""))
                self._send_json(status, payload)
                return

        if method == "POST" and path_only == "/models/unload":
            data = self._parse_json_body(body)
            if data is not None:
                req_m = str(data.get("model") or "")
                reg_sec = sup.find_registered_section(req_m) or sup.find_backend_native_model(req_m)
                if reg_sec and data.get("model") != reg_sec:
                    data["model"] = reg_sec
                    body = json.dumps(data, ensure_ascii=False).encode("utf-8")

        if method == "POST" and path_only in SYNC_STAGE_POST_PATHS and body:
            data = self._parse_json_body(body)
            if data is not None:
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
        path_only = self.path.split("?", 1)[0]
        track_active = not (method == "GET" and path_only in NON_BLOCKING_STREAM_GET_PATHS)
        sup.begin_proxy(track_active=track_active)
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
            sup.end_proxy(track_active=track_active)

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
