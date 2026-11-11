"""工具写进 Obsidian 库的文件：记内容指纹，用户改过就只追加（议题 8）。"""
import hashlib
import json

from memlog import paths
from memlog.summaries import mark_summary_edited


def _fp_file():
    return paths.state_dir() / "fingerprints.json"


def _load() -> dict:
    f = _fp_file()
    return json.loads(f.read_text()) if f.exists() else {}


def _save(data: dict) -> None:
    f = _fp_file()
    f.parent.mkdir(parents=True, exist_ok=True)
    tmp = f.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1))
    tmp.replace(f)


def digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _rel(path) -> str:
    return str(path.relative_to(paths.vault()))


def _write(path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text)
    tmp.replace(path)


def write_managed(path, content: str, kind=None, key=None, db=None, append: str | None = None) -> str:
    """返回 written / appended / skipped。

    append：用户改过时追加到文件末尾的内容；为 None 时不动用户的文件。
    kind / key：对应 summaries 的主键；第一次发现用户改过时把文件内容同步进去并标成 edited。
    """
    fps = _load()
    rel = _rel(path)
    rec = fps.get(rel)
    current = path.read_text() if path.exists() else None
    user_edited = current is not None and (rec is None or rec.get("edited") or digest(current) != rec["hash"])
    if user_edited:
        if db is not None and kind and not (rec or {}).get("edited"):
            mark_summary_edited(db, kind, key, body=current)
        if not append:
            fps[rel] = {"hash": digest(current), "kind": kind, "key": key, "edited": True}
            _save(fps)
            return "skipped"
        text, mode = current.rstrip() + "\n\n" + append.strip() + "\n", "appended"
    else:
        text, mode = content.rstrip() + "\n", "written"
    _write(path, text)
    fps[rel] = {"hash": digest(text), "kind": kind, "key": key, "edited": user_edited}
    _save(fps)
    return mode


def scan_edits(db) -> list[str]:
    """用户在 Obsidian 里改过的托管文件：内容同步进 summaries（edited=1），立即进入检索。"""
    fps = _load()
    changed = []
    for rel, rec in fps.items():
        f = paths.vault() / rel
        if not f.exists():
            continue
        text = f.read_text()
        if digest(text) == rec["hash"]:
            continue
        if rec.get("kind"):
            mark_summary_edited(db, rec["kind"], rec["key"], body=text)
        rec.update(hash=digest(text), edited=True)
        changed.append(rel)
    if changed:
        _save(fps)
    return changed
