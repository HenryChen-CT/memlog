import json
import os

cursor = json.loads(os.environ.get("MEMLOG_CURSOR") or "null")
n = (cursor or {}).get("n", 0)
conv_ok = {"id": "g1", "name": "工作群", "kind": "group"}
conv_no = {"id": "g2", "name": "私人群", "kind": "group"}
for conv, i in ((conv_ok, n), (conv_no, n + 1)):
    print(json.dumps({"type": "event", "event": {
        "id": f"m{i}", "conversation": conv, "ts": "2026-10-20T03:00:00+00:00",
        "actor": {"id": "a", "name": "a"}, "text": f"msg {i}"}}))
print(json.dumps({"type": "event", "event": {"id": "bad"}}))
print("not json")
print(json.dumps({"type": "meta", "key": "projects", "value": ["PRJ"]}))
print(json.dumps({"type": "cursor", "value": {"n": n + 2}}))
