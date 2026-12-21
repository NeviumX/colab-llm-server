"""モデル台帳 (model-sources.json)、カタログ (models*.txt)、プリセット (presets*.ini) の管理と GGUF 名の正規化。

WSL と Colab VM の両方から標準ライブラリのみで動作する。

    python3 model_sources.py merge --into FILE --from FILE [--lock FILE]
    python3 model_sources.py append-catalog --file FILE --source SRC [--alias NAME]
"""

import argparse
import contextlib
import fcntl
import json
import os
from pathlib import Path, PurePosixPath
import re
import secrets
import sys
import time

VERSION = 1
SPLIT_RE = re.compile(r"^(?P<base>.+)-(?P<idx>\d{5})-of-(?P<total>\d{5})\.gguf$", re.IGNORECASE)


def size_text(n):
    n = float(n)
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TB"


def valid_rel_path(key):
    """models フォルダーからの安全な相対パス（直下のファイル名、または サブフォルダー/ファイル名）。"""
    if not isinstance(key, str) or not key or "\\" in key or "\x00" in key or ":" in key:
        return False
    if key.startswith("/") or key.endswith("/"):
        return False
    parts = key.split("/")
    return len(parts) >= 1 and all(p and p not in {".", ".."} and not p.startswith(".") for p in parts)


def is_mmproj_filename(name):
    lower = PurePosixPath(name).name.lower()
    return lower.endswith(".gguf") and "mmproj" in lower


def parse_split_gguf(rel_path):
    """分割 GGUF なら (dir_prefix, base, idx_int, total_int) を返す。単一ファイルなら None。"""
    p = PurePosixPath(rel_path)
    m = SPLIT_RE.match(p.name)
    if not m:
        return None
    parent = "" if str(p.parent) == "." else p.parent.as_posix()
    return parent, m.group("base"), int(m.group("idx")), int(m.group("total"))


def shard_rel_paths(rel_path):
    """分割 GGUF なら 00001..0000N の全シャードの相対パス一覧を返す。単一ファイルなら [rel_path]。"""
    info = parse_split_gguf(rel_path)
    if not info:
        return [rel_path]
    parent, base, _, total = info
    prefix = f"{parent}/" if parent else ""
    # 元ファイルの拡張子の大文字小文字を保つ
    ext = rel_path[-5:]
    return [f"{prefix}{base}-{i:05d}-of-{total:05d}{ext}" for i in range(1, total + 1)]


def primary_shard_rel_path(rel_path):
    """分割 GGUF のどのシャードを渡されても、先頭の 00001 シャードの相対パスを返す。"""
    return shard_rel_paths(rel_path)[0]


def canonical_model_id(rel_path):
    """API や models.ini で使う論理モデル ID。
    例:
      'Qwen3-14B-Q4_K_M.gguf' -> 'Qwen3-14B-Q4_K_M'
      'qwen/Qwen3-32B-00001-of-00002.gguf' -> 'qwen/Qwen3-32B'
    """
    rel_path = rel_path.strip().strip("/")
    info = parse_split_gguf(rel_path)
    if info:
        parent, base, _, _ = info
        return f"{parent}/{base}" if parent else base
    if rel_path.lower().endswith(".gguf"):
        return rel_path[:-5]
    return rel_path


def group_gguf_files(file_entries):
    """[(rel_path, size_bytes), ...] から論理モデル辞書と mmproj 候補を整理する。
    返り値: dict[model_id] -> {
        'id': model_id,
        'primary': primary_rel_path,
        'shards': [rel_path, ...],
        'present_shards': [rel_path, ...],
        'complete': bool,
        'size': total_bytes,
        'mmproj': optional_mmproj_rel_path,
    }
    """
    mmprojs_by_dir = {}
    raw_models = {}

    for rel_path, size in sorted(file_entries):
        if not valid_rel_path(rel_path) or not rel_path.lower().endswith(".gguf"):
            continue
        p = PurePosixPath(rel_path)
        parent = "" if str(p.parent) == "." else p.parent.as_posix()
        if is_mmproj_filename(rel_path):
            mmprojs_by_dir.setdefault(parent, []).append(rel_path)
            continue
        mid = canonical_model_id(rel_path)
        expected = shard_rel_paths(rel_path)
        entry = raw_models.get(mid)
        if entry is None:
            entry = {
                "id": mid,
                "dir": parent,
                "primary": expected[0],
                "shards": expected,
                "present_shards": [],
                "size": 0,
                "mmproj": "",
            }
            raw_models[mid] = entry
        if rel_path not in entry["present_shards"]:
            entry["present_shards"].append(rel_path)
            entry["size"] += int(size or 0)

    for mid, entry in raw_models.items():
        entry["complete"] = set(entry["shards"]).issubset(set(entry["present_shards"]))
        candidates = mmprojs_by_dir.get(entry["dir"], [])
        if len(candidates) == 1:
            entry["mmproj"] = candidates[0]
        elif len(candidates) > 1:
            stem = PurePosixPath(mid).name.lower()
            matched = [c for c in candidates if stem in PurePosixPath(c).name.lower()]
            if len(matched) == 1:
                entry["mmproj"] = matched[0]
        entry.pop("dir", None)
    return raw_models


# ---- 台帳 (model-sources.json) ----

@contextlib.contextmanager
def locked(lock_path):
    if not lock_path:
        yield
        return
    Path(lock_path).parent.mkdir(parents=True, exist_ok=True)
    with open(lock_path, "w", encoding="utf-8") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def read_ledger(path):
    if not path:
        return {}
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return {}
    models = data.get("models") if isinstance(data, dict) else None
    if not isinstance(models, dict):
        return {}
    return {k: v for k, v in models.items() if valid_rel_path(k) and isinstance(v, dict)}


def write_ledger(path, models, mode=None):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name("." + path.name + "." + secrets.token_hex(4) + ".tmp")
    try:
        temporary.write_text(
            json.dumps({"version": VERSION, "models": models}, ensure_ascii=False, indent=2, sort_keys=True),
            encoding="utf-8",
        )
        if mode is not None:
            temporary.chmod(mode)
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def merge_models(base, other):
    merged = dict(base)
    for key, entry in other.items():
        mine = merged.get(key)
        if mine is None or float(entry.get("updated", 0)) > float(mine.get("updated", 0)):
            merged[key] = entry
    return merged


class Ledger:
    def __init__(self, path, lock_path=None):
        self.path = Path(path) if path else None
        self.lock_path = lock_path

    def all(self):
        return read_ledger(self.path)

    def entries(self):
        return {k: v for k, v in self.all().items() if not v.get("removed")}

    def record(self, key, **fields):
        if not self.path or not valid_rel_path(key):
            return
        with locked(self.lock_path):
            models = read_ledger(self.path)
            cur = dict(models.get(key) or {})
            cur.update(fields)
            cur["removed"] = False
            cur["updated"] = time.time()
            models[key] = cur
            write_ledger(self.path, models)


# ---- カタログ (config/models.txt + models.local.txt) ----

def read_catalog_files(*paths):
    """カタログファイルを順に読み、後から読んだもので同じ名前を上書きする。
    1 行の書式:
      <URL または hf:owner/repo:quant> [エイリアスまたは保存名] [mmproj=<URL または hf:owner/repo[:pat] または Driveパス>]
    返り値: dict[alias_or_id] -> {
        'id': id, 'source': url_or_hf, 'filename': optional_filename,
        'mmproj': optional_mmproj_spec, 'explicit_alias': bool,
    }
    """
    items = {}
    for p in paths:
        if not p or not Path(p).is_file():
            continue
        try:
            lines = Path(p).read_text(encoding="utf-8", errors="replace").replace("\r", "").splitlines()
        except OSError:
            continue
        for raw in lines:
            line = raw.split("#", 1)[0].strip()
            if not line:
                continue
            tokens = line.split()
            source = tokens[0].strip()
            alias = ""
            mmproj = ""
            for tok in tokens[1:]:
                if tok.lower().startswith("mmproj="):
                    mmproj = tok.split("=", 1)[1].strip()
                elif not alias:
                    alias = tok.strip()
            explicit_alias = bool(alias)
            if not alias:
                alias = infer_alias_from_source(source)
            if not alias:
                continue
            mid = canonical_model_id(alias)
            filename = alias if alias.lower().endswith(".gguf") else ""
            prev = items.get(mid) or {}
            items[mid] = {
                "id": mid,
                "source": source,
                "filename": filename,
                "mmproj": mmproj or prev.get("mmproj", ""),
                "explicit_alias": explicit_alias,
            }
    return items


# ---- ステージ済みモデルのメタ情報 (別リポジトリの mmproj 紐付け・エイリアス解決) ----

def read_model_meta(state_dir):
    if not state_dir:
        return {}
    path = Path(state_dir) / "model-meta.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError, TypeError):
        return {}


def update_model_meta(state_dir, model_id, mmproj_rel="", mmproj_path="", preferred_id="", source="", aliases=()):
    if not state_dir or not model_id:
        return
    state_dir = Path(state_dir)
    path = state_dir / "model-meta.json"
    lock_path = state_dir / "meta.lock"
    with locked(lock_path):
        meta = read_model_meta(state_dir)
        cur = dict(meta.get(model_id) or {})
        if mmproj_rel:
            cur["mmproj_rel"] = mmproj_rel
        if mmproj_path:
            cur["mmproj_path"] = mmproj_path
        if preferred_id:
            cur["preferred_id"] = preferred_id
        if source:
            cur["source"] = source
        existing_aliases = set(cur.get("aliases") or [])
        for a in (aliases or ()):
            if a and a != model_id:
                existing_aliases.add(a)
        if preferred_id and preferred_id != model_id:
            existing_aliases.add(preferred_id)
        if existing_aliases:
            cur["aliases"] = sorted(existing_aliases)
        meta[model_id] = cur
        tmp = path.with_name("." + path.name + "." + secrets.token_hex(4) + ".tmp")
        tmp.write_text(json.dumps(meta, ensure_ascii=False, indent=2, sort_keys=True), encoding="utf-8")
        os.replace(tmp, path)


def infer_alias_from_source(source):
    if source.startswith("hf:"):
        body = source[3:].split("@", 1)[0]
        parts = body.split(":", 1)
        repo_name = parts[0].rsplit("/", 1)[-1]
        if len(parts) == 2 and parts[1]:
            suffix = parts[1].strip("*")
            if suffix.lower().endswith(".gguf"):
                return PurePosixPath(suffix).name
            return f"{repo_name}-{suffix}"
        return repo_name
    if source.startswith("https://"):
        path_part = source.split("?", 1)[0].rstrip("/")
        last = path_part.rsplit("/", 1)[-1]
        if last:
            return last
    return ""


def append_catalog(path, source, alias=""):
    path = Path(path)
    existing = read_catalog_files(path)
    mid = canonical_model_id(alias or infer_alias_from_source(source))
    if mid and mid in existing and existing[mid].get("source") == source:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    line = f"{source}\t{alias}\n" if alias else f"{source}\n"
    prefix = ""
    if path.is_file():
        content = path.read_text(encoding="utf-8", errors="replace")
        if content and not content.endswith("\n"):
            prefix = "\n"
    with path.open("a", encoding="utf-8") as f:
        f.write(prefix + line)


# ---- プリセット INI (config/presets.ini + presets.local.ini) ----

def read_presets_ini(*paths):
    """INI 形式のプリセットを順に読み、セクションごとにキーを重ねる。空文字の値はキーを消す。"""
    sections = {}
    for p in paths:
        if not p or not Path(p).is_file():
            continue
        try:
            lines = Path(p).read_text(encoding="utf-8", errors="replace").replace("\r", "").splitlines()
        except OSError:
            continue
        current = None
        for raw in lines:
            stripped = raw.strip()
            if not stripped or stripped.startswith(("#", ";")):
                continue
            if stripped.startswith("[") and stripped.endswith("]"):
                sec_name = stripped[1:-1].strip()
                if sec_name != "*":
                    sec_name = canonical_model_id(sec_name)
                current = sections.setdefault(sec_name, {})
                continue
            if current is not None and "=" in stripped:
                k, v = stripped.split("=", 1)
                k = k.strip()
                v = v.strip()
                if len(v) >= 2 and v[0] == v[-1] and v[0] in {'"', "'"}:
                    v = v[1:-1]
                if not k:
                    continue
                if v == "":
                    current.pop(k, None)
                else:
                    current[k] = v
    return sections


def format_models_ini(global_opts, model_sections):
    """llama-server --models-preset に渡す INI テキストを生成する。"""
    out = []
    if global_opts:
        out.append("[*]")
        for k, v in global_opts.items():
            if v is not None and str(v) != "":
                out.append(f"{k} = {v}")
        out.append("")
    for mid in sorted(model_sections):
        opts = model_sections[mid]
        out.append(f"[{mid}]")
        for k, v in opts.items():
            if v is not None and str(v) != "":
                out.append(f"{k} = {v}")
        out.append("")
    return "\n".join(out) + "\n"


def main():
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="cmd", required=True)
    p_merge = sub.add_parser("merge")
    p_merge.add_argument("--into", required=True)
    p_merge.add_argument("--from", dest="source", required=True)
    p_merge.add_argument("--lock", default="")

    p_app = sub.add_parser("append-catalog")
    p_app.add_argument("--file", required=True)
    p_app.add_argument("--source", required=True)
    p_app.add_argument("--alias", default="")

    args = parser.parse_args()
    if args.cmd == "merge":
        with locked(args.lock):
            merged = merge_models(read_ledger(args.into), read_ledger(args.source))
            write_ledger(args.into, merged)
    elif args.cmd == "append-catalog":
        append_catalog(args.file, args.source, args.alias)
    return 0


if __name__ == "__main__":
    sys.exit(main())
