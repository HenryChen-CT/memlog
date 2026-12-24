"""检索回归集：在冻结的数据快照上重放真实查询，和基线比较（借鉴 memory-hub 的冻结基线 + 绝对门禁）。

    memlog eval-search freeze           冻结快照（库 + 向量索引）、整理查询集和隐式标注
    memlog eval-search run              跑一遍，和基线比较，输出差异报告；门禁不过时退出码 1
    memlog eval-search run --baseline   跑一遍并把结果存成新基线（改动经人确认是变好之后用）

数据都在 <memlog home>/eval/ 下：snapshot/（MEMLOG_HOME 布局的只读副本）、queries.json、
baseline.json、reports/。手写门禁在仓库 eval/gates.json。

查询集来自 state/usage.jsonl 里 agent 真实调过的 search_memory。隐式标注：同一目录里搜索之后
5 次调用内用 get_context 点开的 id，如果冻结时它就在这次搜索结果里，就当作这次查询的相关结果。
"""
import json
import os
import shutil
import sqlite3
import statistics
import subprocess
import time
from datetime import datetime
from pathlib import Path

from memlog import paths

TOP = 5
FOLLOW_WINDOW = 5
P95_LIMIT_MS = 1000
GATES_FILE = paths.REPO / "eval" / "gates.json"


def eval_dir() -> Path:
    return paths.home() / "eval"


def _snapshot() -> Path:
    return eval_dir() / "snapshot"


# ---------- 查询集 ----------

def _usage_rows(path: Path) -> list[dict]:
    rows = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            rows.append(json.loads(line))
        except ValueError:
            continue
    return rows


def collect_queries(rows: list[dict]) -> list[dict]:
    """去重后的真实查询，每条带上之后点开过的 id（候选标注，冻结时再核对）。"""
    out: dict[tuple, dict] = {}
    for i, r in enumerate(rows):
        if r.get("tool") != "search_memory" or not r.get("arg"):
            continue
        opts = {k: v for k, v in (r.get("options") or {}).items() if k in ("since", "until", "source", "person")}
        key = (r["arg"], json.dumps(opts, sort_keys=True))
        q = out.setdefault(key, {"query": r["arg"], "options": opts, "clicked": []})
        for nxt in rows[i + 1:i + 1 + FOLLOW_WINDOW]:
            if nxt.get("tool") == "search_memory" and nxt.get("cwd") == r.get("cwd"):
                break                                   # 下一次搜索之后点开的算下一次的
            if nxt.get("tool") == "get_context" and nxt.get("cwd") == r.get("cwd") and nxt.get("arg"):
                if nxt["arg"] not in q["clicked"]:
                    q["clicked"].append(nxt["arg"])
    return list(out.values())


def _same(uid: str, clicked: str) -> bool:
    """qq: 和 qqdb: 是同一类出处，get_context 两种写法都接受。"""
    if uid == clicked:
        return True
    a, _, x = uid.partition(":")
    b, _, y = clicked.partition(":")
    return x == y and {a, b} <= {"qq", "qqdb"}


# ---------- 运行 ----------

def _run_one(db, q: dict, real_marker: Path | None) -> dict:
    from memlog import search
    if real_marker is not None:            # 让正在跑的核心停一下后台向量补算，别和查询抢 Ollama
        try:
            real_marker.touch()
        except OSError:
            pass
    start = time.perf_counter()
    res = search.search_memory(db, q["query"], **q["options"])
    ms = round((time.perf_counter() - start) * 1000)
    hits = res["hits"]
    return {
        "top": [h.get("uid") for h in hits[:10]],
        "match": [h.get("match") for h in hits[:10]],
        "sources": [h.get("source") for h in hits[:10]],
        "snips": {h.get("uid"): _snip(h) for h in hits[:10]},
        "empty": not hits,
        "weak": bool(hits) and not any(h.get("match") == "exact" for h in hits[:12]),
        "notes": res.get("notes") or [],
        "vector_ok": (res.get("vector") or {}).get("ok"),
        "ms": ms,
    }


SNIP_CHARS = 60


def _snip(hit: dict) -> str:
    """差异报告里一条结果的可读摘要：只看 id 没法判断变好还是变坏。"""
    text = " ".join(str(hit.get("text") or hit.get("title") or "").split())
    if len(text) > SNIP_CHARS:
        text = text[:SNIP_CHARS] + "…"
    head = " · ".join(str(x) for x in (hit.get("source"), hit.get("conv_name"), hit.get("actor_name"),
                                         str(hit.get("ts") or "")[:10]) if x)
    return f"{head} · {hit.get('match') or ''} · {text}"


def run_queries(queries: list[dict], snapshot: Path | None = None) -> dict:
    """在快照上跑全部查询。向量没算出来的重跑一次（Ollama 偶发排队），仍失败的如实记下。"""
    snapshot = snapshot or _snapshot()
    real_marker = paths.state_dir() / "query.active"
    old_home = os.environ.get("MEMLOG_HOME")
    os.environ["MEMLOG_HOME"] = str(snapshot)
    try:
        db = sqlite3.connect(snapshot / "memlog.db", check_same_thread=False)   # 快照是副本，索引补齐时可能要写
        db.row_factory = sqlite3.Row
        from memlog.people import ensure_people
        ensure_people(db)                   # 快照冻结得比人员对应（persons / handles）早：补上表并迁移，和线上一致
        from memlog.vector import embed
        embed(["warm up"], timeout=30)      # 先把模型加载好，免得第一条查询的耗时和超时失真
        for q in queries[:3]:               # 刚复制的快照不在页缓存里，第一条查询 chat 层会超时（冻结时实测）
            _run_one(db, q, None)
        results = {}
        for q in queries:
            r = _run_one(db, q, real_marker)
            if r["vector_ok"] is False or _layer_trouble(r):    # 偶发的排队 / 超时重跑一次，仍然有就如实记下
                time.sleep(1)
                r = _run_one(db, q, real_marker)
            results[_key(q)] = r
        db.close()
        return results
    finally:
        if old_home is None:
            os.environ.pop("MEMLOG_HOME", None)
        else:
            os.environ["MEMLOG_HOME"] = old_home


def _layer_trouble(r: dict) -> bool:
    return any("层" in n and ("超时" in n or "失败" in n) for n in r["notes"])


def _key(q: dict) -> str:
    return q["query"] + " " + json.dumps(q["options"], sort_keys=True, ensure_ascii=False)


# ---------- 门禁与比较 ----------

def check_gate(gate: dict, r: dict) -> str | None:
    """手写门禁。返回 None 表示通过，否则返回原因。"""
    expect = gate["expect"]
    if expect == "weak":           # 负例：不能有直接命中，要么搜空，要么带「可能不相关」
        if not (r["empty"] or r["weak"]):
            return f"负例出现了直接命中：{r['top'][:3]}"
    elif expect == "exact":
        want = gate.get("source")
        ok = [s for s, m in zip(r["sources"][:TOP], r["match"][:TOP])
              if m == "exact" and (not want or s == want)]
        if not ok:
            return f"前 {TOP} 名没有{want or ''}直接命中：{list(zip(r['sources'][:TOP], r['match'][:TOP]))}"
    elif expect == "only":         # 指定了来源时，前几名只能是这个来源（不能混进别的来源，比如 agent session）
        want = gate["source"]
        bad = sorted({s for s in r["sources"][:TOP] if s != want})
        if bad:
            return f"前 {TOP} 名混进了 {bad}，只应该有 {want}"
    elif expect == "hit":
        if not any(_same(u or "", gate["id"]) for u in r["top"][:TOP]):
            return f"{gate['id']} 不在前 {TOP} 名"
    return None


def _rank(top: list, label: str) -> int | None:
    for i, uid in enumerate(top):
        if _same(uid or "", label):
            return i + 1
    return None


def _p95(values: list[int]) -> int:
    if not values:
        return 0
    values = sorted(values)
    return values[min(len(values) - 1, int(round(0.95 * (len(values) - 1))))]


def compare(queries: list[dict], cur: dict, base: dict | None, gates: list[dict]) -> tuple[str, bool]:
    """差异报告（markdown）和门禁是否全部通过。"""
    lines, failed = [], []
    ms = [r["ms"] for r in cur.values()]
    labelled = [(q, lb) for q in queries for lb in q.get("labels", [])]
    hit5 = sum(1 for q, lb in labelled if (_rank(cur[_key(q)]["top"], lb) or 99) <= TOP)
    stats = {
        "查询": len(cur),
        "搜空": sum(r["empty"] for r in cur.values()),
        "只有弱匹配": sum(r["weak"] for r in cur.values()),
        "向量没算出来": sum(r["vector_ok"] is False for r in cur.values()),
        "层超时/失败": sum(_layer_trouble(r) for r in cur.values()),
        f"标注在前 {TOP}": f"{hit5}/{len(labelled)}",
        "p50 ms": int(statistics.median(ms)) if ms else 0,
        "p95 ms": _p95(ms),
    }
    lines.append(f"# 检索回归 {datetime.now():%Y-%m-%d %H:%M}\n")
    if base:
        bms = [r["ms"] for r in base.values()]
        bhit5 = sum(1 for q, lb in labelled if _key(q) in base and (_rank(base[_key(q)]["top"], lb) or 99) <= TOP)
        bstats = {
            "搜空": sum(r["empty"] for r in base.values()),
            "只有弱匹配": sum(r["weak"] for r in base.values()),
            "向量没算出来": sum(r["vector_ok"] is False for r in base.values()),
            "层超时/失败": sum(_layer_trouble(r) for r in base.values()),
            f"标注在前 {TOP}": f"{bhit5}/{len(labelled)}",
            "p50 ms": int(statistics.median(bms)) if bms else 0,
            "p95 ms": _p95(bms),
        }
    else:
        bstats = {}
    lines.append("| 指标 | 本次 | 基线 |\n|---|---|---|")
    for k, v in stats.items():
        lines.append(f"| {k} | {v} | {bstats.get(k, '')} |")

    # 绝对门禁
    lines.append("\n## 门禁\n")
    if stats["p95 ms"] > P95_LIMIT_MS:
        failed.append(f"p95 {stats['p95 ms']} ms 超过 {P95_LIMIT_MS} ms")
    if stats["层超时/失败"]:
        failed.append(f"{stats['层超时/失败']} 条查询有层超时或失败")
    for g in gates:
        r = cur.get(_key({"query": g["query"], "options": g.get("options", {})}))
        why = "没有跑到" if r is None else check_gate(g, r)
        if why:
            failed.append(f"「{g['query']}」（{g.get('note', g['expect'])}）：{why}")
    # 相对门禁：基线里在前 5 的标注掉出前 5
    if base:
        for q, lb in labelled:
            b = base.get(_key(q))
            if not b:
                continue
            br, cr = _rank(b["top"], lb), _rank(cur[_key(q)]["top"], lb)
            if (br or 99) <= TOP and (cr or 99) > TOP:
                failed.append(f"「{q['query']}」的标注 {lb} 从第 {br} 名掉到 {cr or '10 名外'}")
    lines += [f"- ❌ {f}" for f in failed] or ["- 全部通过"]

    # 差异明细：前 5 名变了的查询，交给人判断变好还是变坏
    if base:
        changed = []
        for q in queries:
            k = _key(q)
            if k not in base:
                continue
            b, c = base[k], cur[k]
            if b["top"][:TOP] != c["top"][:TOP] or b["empty"] != c["empty"]:
                changed.append((q, b, c))
        lines.append(f"\n## 前 {TOP} 名有变化的查询（{len(changed)} 条）\n")
        for q, b, c in changed[:60]:
            opt = f" {q['options']}" if q["options"] else ""
            gone = [u for u in b["top"][:TOP] if u not in c["top"][:TOP]]
            new = [u for u in c["top"][:TOP] if u not in b["top"][:TOP]]
            lines.append(f"- 「{q['query']}」{opt}")
            if b["empty"] != c["empty"]:
                lines.append(f"  - 搜空：{b['empty']} → {c['empty']}")
            for title, uids, src in ((f"移出前 {TOP}", gone, b), (f"新进前 {TOP}", new, c)):
                if uids:
                    lines.append(f"  - {title}：")
                    lines += [f"    - `{u}` {src.get('snips', {}).get(u, '')}" for u in uids]
            if not gone and not new and b["top"][:TOP] != c["top"][:TOP]:
                lines.append("  - 只是顺序变了")
        if len(changed) > 60:
            lines.append(f"- ……另有 {len(changed) - 60} 条")
    return "\n".join(lines) + "\n", not failed


# ---------- 命令 ----------

def freeze(force: bool = False) -> str:
    """冻结快照：先克隆向量索引、再用 sqlite 备份接口复制库（库比索引新，打开时索引会自己补齐）。"""
    snap = _snapshot()
    if snap.exists():
        if not force:
            raise SystemExit(f"快照已存在：{snap}。重新冻结会让旧基线失效，确认要换请加 --force")
        shutil.rmtree(snap)
        for name in ("baseline.json", "queries.json"):
            (eval_dir() / name).unlink(missing_ok=True)
    (snap / "state").mkdir(parents=True)
    vectors = paths.state_dir() / "vectors"
    if vectors.exists():
        # APFS 克隆：不占额外空间（向量索引 400MB+）；不支持时退回普通复制
        if subprocess.run(["cp", "-cR", str(vectors), str(snap / "state" / "vectors")],
                          capture_output=True).returncode != 0:
            shutil.copytree(vectors, snap / "state" / "vectors")
    src = sqlite3.connect(paths.db_path())
    dst = sqlite3.connect(snap / "memlog.db")
    with dst:
        src.backup(dst)
    src.close()
    dst.close()

    queries = collect_queries(_usage_rows(paths.state_dir() / "usage.jsonl"))
    gates = load_gates()
    known = {_key(q) for q in queries}
    for g in gates:                      # 手写门禁的查询也要跑
        q = {"query": g["query"], "options": g.get("options", {}), "clicked": []}
        if _key(q) not in known:
            queries.append(q)
            known.add(_key(q))
    results = run_queries(queries, snap)
    for q in queries:                    # 点开的 id 冻结时就在结果里，才算这次查询的标注
        top = results[_key(q)]["top"]
        q["labels"] = [c for c in q.pop("clicked", []) if _rank(top, c)]
    (eval_dir() / "queries.json").write_text(json.dumps(queries, ensure_ascii=False, indent=1), encoding="utf-8")
    _save(eval_dir() / "baseline.json", results)
    n_labels = sum(len(q["labels"]) for q in queries)
    return (f"已冻结：{snap}\n查询 {len(queries)} 条（其中手写门禁 {len(gates)} 条），隐式标注 {n_labels} 个；"
            f"基线已写入 {eval_dir() / 'baseline.json'}")


def load_gates() -> list[dict]:
    try:
        return json.loads(GATES_FILE.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return []


def _save(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


def run(save_baseline: bool = False) -> tuple[str, bool]:
    qpath, bpath = eval_dir() / "queries.json", eval_dir() / "baseline.json"
    if not qpath.exists():
        raise SystemExit("还没有快照，先运行 memlog eval-search freeze")
    queries = json.loads(qpath.read_text(encoding="utf-8"))
    base = json.loads(bpath.read_text(encoding="utf-8")) if bpath.exists() else None
    cur = run_queries(queries)
    report, ok = compare(queries, cur, base, load_gates())
    out = eval_dir() / "reports" / f"{datetime.now():%Y%m%d-%H%M%S}.md"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(report, encoding="utf-8")
    if save_baseline:
        _save(bpath, cur)
        report += f"\n已存为新基线：{bpath}\n"
    return report + f"\n报告：{out}\n", ok
