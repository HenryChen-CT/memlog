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
    put(s, "a", "我没有权限", actor="Sam Ortiz", ts="2026-10-18T09:00:00+00:00")
    put(s, "b", "权限已开通", actor="Kai Xu", ts="2026-10-20T09:00:00+00:00")
    put(s, "c", "今天天气不错", actor="Sam Ortiz", ts="2026-10-20T10:00:00+00:00")
    maintain_embeddings(s, embed_fn=fake_embed, batch=10)

    hits = lambda **kw: [h["id"] for h in search_vector(s.db, "权限", embed_fn=fake_embed, **kw)]
    assert hits() == ["a", "b"]                       # c 相似度为 0，被下限挡住
    assert hits(person="Sam") == ["a"]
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
