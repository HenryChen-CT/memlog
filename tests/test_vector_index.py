import numpy as np

from memlog.events import parse_event
from memlog.store import Store
from memlog.vector import maintain_embeddings, search_vector
from memlog.vector_index import VectorIndex


def put(s, id, text, ts="2026-10-19T09:00:00+00:00", actor="Rowan Park", source="slack"):
    s.upsert(parse_event({"id": id, "conversation": {"id": "c", "name": "c", "kind": "public"},
                          "ts": ts, "actor": {"id": actor, "name": actor}, "text": text}, source=source))


def fake_embed(texts, model=None):
    """含「权限」的指向第一维，含「发布」的指向第二维，其余第三维。"""
    def one(t):
        if "权限" in t:
            return np.array([1.0, 0.0, 0.0])
        if "发布" in t:
            return np.array([0.0, 1.0, 0.0])
        return np.array([0.0, 0.0, 1.0])
    return [one(t) for t in texts]


def ids(hits):
    return [h["id"] for h in hits]


def test_indexed_search_matches_and_builds_file(memlog_env):
    s = Store()
    put(s, "a", "我没有权限")
    put(s, "b", "UAT 发布好了")
    maintain_embeddings(s, embed_fn=fake_embed, batch=10)
    assert ids(search_vector(s.db, "权限问题", embed_fn=fake_embed)) == ["a"]
    assert VectorIndex(s.db, "bge-m3").meta_path.exists()


def test_new_and_reembedded_vectors_are_picked_up(memlog_env):
    s = Store()
    put(s, "a", "我没有权限")
    maintain_embeddings(s, embed_fn=fake_embed, batch=10)
    assert ids(search_vector(s.db, "权限", embed_fn=fake_embed)) == ["a"]
    put(s, "b", "也是权限的事")                       # 新消息：追加
    maintain_embeddings(s, embed_fn=fake_embed, batch=10)
    assert sorted(ids(search_vector(s.db, "权限", embed_fn=fake_embed))) == ["a", "b"]
    put(s, "a", "改成发布的事了")                     # 改了正文：旧向量作废，重新算的才算数
    maintain_embeddings(s, embed_fn=fake_embed, batch=10)
    assert ids(search_vector(s.db, "权限", embed_fn=fake_embed)) == ["b"]
    assert ids(search_vector(s.db, "发布", embed_fn=fake_embed)) == ["a"]


def test_deleted_events_and_filters(memlog_env):
    s = Store()
    put(s, "old", "权限 旧的", ts="2026-10-01T09:00:00+00:00")
    put(s, "new", "权限 新的", ts="2026-10-20T09:00:00+00:00", actor="kai")
    maintain_embeddings(s, embed_fn=fake_embed, batch=10)
    assert ids(search_vector(s.db, "权限", since="2026-10-10", embed_fn=fake_embed)) == ["new"]
    assert ids(search_vector(s.db, "权限", person="kai", embed_fn=fake_embed)) == ["new"]
    s.forget("slack", conv_id="c")
    assert search_vector(s.db, "权限", embed_fn=fake_embed) == []


def test_corrupt_index_is_rebuilt(memlog_env):
    import gc
    s = Store()
    put(s, "a", "我没有权限")
    maintain_embeddings(s, embed_fn=fake_embed, batch=10)
    search_vector(s.db, "权限", embed_fn=fake_embed)
    index = VectorIndex(s.db, "bge-m3")
    index.clear_cache()
    gc.collect()
    index.vec_path.write_bytes(b"")                   # 文件被截断
    assert ids(search_vector(s.db, "权限", embed_fn=fake_embed)) == ["a"]


def test_many_rewrites_trigger_rebuild(memlog_env):
    s = Store()
    put(s, "a", "权限 0")
    maintain_embeddings(s, embed_fn=fake_embed, batch=10)
    for i in range(1, 6):
        search_vector(s.db, "权限", embed_fn=fake_embed)
        put(s, "a", f"权限 {i}")
        maintain_embeddings(s, embed_fn=fake_embed, batch=10)
    search_vector(s.db, "权限", embed_fn=fake_embed)
    loaded = VectorIndex(s.db, "bge-m3").load()
    assert loaded["count"] <= 2                       # 失效行太多时整份重建，不会无限变长
    assert s.db.execute("select count(*) from embedding_log").fetchone()[0] <= 1
