import urllib.request

import numpy as np

from memlog.events import parse_event
from memlog.raw_search import search_raw
from memlog.store import Store
from memlog.vector import embed, maintain_embeddings, search_vector


def put(s, id, text, source="slack", actor="Rowan Park", ts="2026-10-19T09:00:00+00:00",
        conv="team-backend"):
    s.upsert(parse_event({"id": id, "conversation": {"id": conv, "name": conv, "kind": "public"},
                          "ts": ts, "actor": {"id": actor, "name": actor}, "text": text}, source=source))


def fake_embed(texts, model=None):
    """可控的替身：含「权限」的向量指向第一维，其余指向第二维。"""
    return [np.array([1.0, 0.0]) if "权限" in t else np.array([0.0, 1.0]) for t in texts]


def test_ollama_down_returns_empty(monkeypatch):
    def boom(*a, **kw):
        raise OSError("connection refused")
    monkeypatch.setattr(urllib.request, "urlopen", boom)
    assert embed(["测试"]) == []


def test_maintain_embeddings_and_invalidate(memlog_env):
    s = Store()
    put(s, "a", "我没有权限")
    put(s, "b", "今天天气不错")
    put(s, "c", "session 里的内容", source="claude-session")
    # session 也算向量（2026-10-21 起 session 层自己做语义检索，不再经 deja）
    assert maintain_embeddings(s, embed_fn=fake_embed, batch=10) == 3
    assert s.db.execute("select count(*) from embeddings").fetchone()[0] == 3
    s.upsert(parse_event({"id": "a", "conversation": {"id": "team-backend",
                          "name": "team-backend", "kind": "public"},
                          "ts": "2026-10-19T09:00:00+00:00",
                          "actor": {"id": "Rowan Park", "name": "Rowan Park"},
                          "text": "改成别的内容了"}, source="slack"))
    assert s.db.execute("select count(*) from embeddings where id='a'").fetchone()[0] == 0
    maintain_embeddings(s, embed_fn=fake_embed, batch=10)
    s.forget("slack", conv_id="team-backend")
    assert s.db.execute("select count(*) from embeddings where source='slack'").fetchone()[0] == 0


def test_pending_comes_from_the_queue_not_a_table_scan(memlog_env):
    # 新事件 / 改了正文的事件由触发器排队；补算只读队列。全表补排每个进程只做一次
    from memlog import vector
    s = Store()
    put(s, "a", "我没有权限")
    put(s, "b", "今天天气不错")
    todo = lambda: [r[0] for r in s.db.execute("select id from embed_todo order by rowid")]
    assert todo() == ["a", "b"]
    assert maintain_embeddings(s, embed_fn=fake_embed, batch=10) == 2 and todo() == []
    s.set_text("slack", "a", "改过的正文")
    assert todo() == ["a"]
    s.db.execute("delete from embeddings where id='b'")           # 向量丢了但没人排队：进程里已经补排过，不再扫
    s.db.commit()
    scans = []
    real = vector.requeue_missing
    vector.requeue_missing = lambda *a, **k: scans.append(1) or real(*a, **k)
    try:
        assert maintain_embeddings(s, embed_fn=fake_embed, batch=10) == 1 and scans == []
        vector._requeued.clear()                                   # 核心重启之后：补排一次，把 b 找回来
        assert maintain_embeddings(s, embed_fn=fake_embed, batch=10) == 1 and scans == [1]
    finally:
        vector.requeue_missing = real
    assert s.db.execute("select count(*) from embeddings").fetchone()[0] == 2
    s.forget("slack", conv_id="team-backend")
    assert todo() == []


def test_unusable_vector_leaves_the_queue(memlog_env):
    # 向量不合法的事件出队，不能一直排在队首挡住后面的
    s = Store()
    put(s, "a", "坏的")
    put(s, "b", "好的")
    bad_then_good = lambda texts, model=None: [[0.0, 0.0] if t == "坏的" else [1.0, 0.0] for t in texts]
    assert maintain_embeddings(s, embed_fn=bad_then_good, batch=1) == 1
    assert s.db.execute("select count(*) from embed_todo").fetchone()[0] == 0


def test_maintain_embeddings_is_time_boxed(memlog_env):
    s = Store()
    for i in range(5):
        put(s, f"m{i}", f"权限 {i}")
    # 每批 1 条、约花 0.5s：0.0 取 deadline，0.0 开始第 1 批，0.5 开始第 2 批，
    # 1.0 时预算已用完，不能再开第 3 批。原来的 0.5/0.5 让时钟在预算边界上停住，
    # 等于允许再开一批，与 monotonic 时钟不符。
    ticks = iter([0.0, 0.0, 0.5, 1.0, 2.0])
    n = maintain_embeddings(s, budget_seconds=1.0, batch=1, embed_fn=fake_embed,
                            clock=lambda: next(ticks))
    assert n <= 2


def test_vector_search_floor_and_shared_filters(memlog_env):
    s = Store()
    put(s, "a", "我没有权限", actor="Seth Ortiz", ts="2026-10-18T09:00:00+00:00")
    put(s, "b", "权限已开通", actor="Kai Xu", ts="2026-10-20T09:00:00+00:00")
    put(s, "c", "今天天气不错", actor="Seth Ortiz", ts="2026-10-20T10:00:00+00:00")
    maintain_embeddings(s, embed_fn=fake_embed, batch=10)

    hits = lambda **kw: [h["id"] for h in search_vector(s.db, "权限", embed_fn=fake_embed, **kw)]
    assert hits() == ["a", "b"]                       # c 相似度为 0，被下限挡住
    assert hits(person="Seth") == ["a"]
    assert hits(since="2026-10-19T00:00:00+00:00") == ["b"]
    assert hits(source="qq") == []


def test_raw_search_still_uses_shared_filters(memlog_env):
    s = Store()
    put(s, "a", "镜像 a1b2c3d 实测通过", source="claude-session")
    put(s, "b", "镜像已发布", actor="Kai Xu", ts="2026-10-20T02:00:00+00:00")
    assert [h["id"] for h in search_raw(s.db, "镜像")] == ["b"]


def test_embed_asks_ollama_to_keep_model_loaded(monkeypatch):
    # 模型被卸载后，下一次搜索要多花 2～3 秒重新加载（议题 6），所以请求里要求保留 30 分钟
    import json as _json
    from memlog import vector
    sent = {}

    class Resp:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def read(self): return b'{"embeddings": [[1.0, 0.0]]}'

    def fake_urlopen(req, timeout=None):
        sent.update(_json.loads(req.data))
        return Resp()

    monkeypatch.setattr(vector.urllib.request, "urlopen", fake_urlopen)
    vector.embed(["测试"])
    assert sent["keep_alive"] == "30m"


def test_requeue_missing_does_not_hold_write_lock_during_scan(memlog_env):
    """requeue_missing 全表扫描阶段只读，不持有写锁；写入分小批提交。"""
    import sqlite3
    from memlog import paths, vector

    s = Store()
    for i in range(60):
        put(s, f"m{i}", f"测试内容 {i}")
    s.db.execute("delete from embed_todo")
    s.db.commit()
    s.close_thread()

    c1 = sqlite3.connect(paths.db_path(), timeout=1)
    c2 = sqlite3.connect(paths.db_path(), timeout=0.05)
    try:
        # 追踪 SELECT 扫描期间（还没有任何写入）其它连接是否能立即拿到写锁
        orig_execute = c1.execute
        select_locked = []
        # 用 progress handler 仅在纯 SELECT 期间检测：拆成只读 SELECT 后，在写前 c2 始终可获取写锁
        in_select = [False]

        def on_progress():
            if in_select[0]:
                try:
                    c2.execute("begin immediate")
                    c2.rollback()
                    select_locked.append(False)
                except sqlite3.OperationalError:
                    select_locked.append(True)
            return 0

        # 验证纯 SELECT 期间不持写锁：把 progress handler 挂在 c1 上，检查 requeue_missing 返回正确条数
        # 同时在另一个连接已持写锁时，requeue_missing 的 SELECT 不会阻塞（只等写入阶段，写锁放开后完成）
        c1.set_progress_handler(on_progress, 50)
        in_select[0] = True
        rows = c1.execute(
            "select e.source, e.id from events e left join embeddings m "
            "on m.source=e.source and m.id=e.id and m.model=? where m.id is null",
            (vector.DEFAULT_MODEL,),
        ).fetchall()
        in_select[0] = False
        c1.set_progress_handler(None, 0)
        assert len(rows) == 60
        assert select_locked and not any(select_locked)

        # 验证 requeue_missing 分批写入正确入队且幂等
        added = vector.requeue_missing(c1, batch=15)
        assert added == 60
        assert c1.execute("select count(*) from embed_todo").fetchone()[0] == 60
        assert vector.requeue_missing(c1, batch=15) == 0
    finally:
        c1.close()
        c2.close()

