"""agent session 的「做了什么 → 结果」。

以前日报素材每个 session 只列「我：…」的提问，session 概览只给开头结尾几条，于是把已经做完的事
（gradle check 修好、PR 已合并）当成「没看到结果」（2026-10-23 的实际事故）。这里把一个 session 切成
一问一答：每条提问 → 下一次提问前 agent 的最后一条回复，加上这期间改过的文件、提交、推送和写入类工具调用
（插件记在 extra.actions 里）。
"""
import json
import os

CONCLUSION_MIN_CHARS = 80


def _extra(row) -> dict:
    try:
        return json.loads(row["extra"] or "{}")
    except (TypeError, ValueError):
        return {}


def turns(rows) -> list[dict]:
    """rows：同一个 session 的事件，按时间排好。返回 [{prompt, result, actions}]；开头没有提问的回复归到一个空提问下。"""
    out: list[dict] = []
    for r in rows:
        if r["is_me"]:
            out.append({"prompt": r, "result": None, "actions": []})
            continue
        if not out:
            out.append({"prompt": None, "result": None, "actions": []})
        turn = out[-1]
        turn["result"] = r
        for a in _extra(r).get("actions") or []:
            if a not in turn["actions"]:
                turn["actions"].append(a)
    return out


def conclusion(rows):
    """整个 session 的结论：最后一条像样的 agent 回复（太短的「好的」不算）。"""
    agent = [r for r in rows if not r["is_me"]]
    for r in reversed(agent):
        if len(r["text"] or "") >= CONCLUSION_MIN_CHARS:
            return r
    return agent[-1] if agent else None


def all_actions(rows) -> list[dict]:
    seen: list[dict] = []
    for r in rows:
        for a in _extra(r).get("actions") or []:
            if a not in seen:
                seen.append(a)
    return seen


def actions_text(actions, max_files: int = 6) -> str:
    """「改动 A.java、B.py；提交「…」；git push …；Jira 写入 …」，没有动作返回空串。"""
    files = [os.path.basename(a["target"]) for a in actions if a["kind"] == "edit"]
    parts = []
    if files:
        more = f" 等 {len(files)} 个文件" if len(files) > max_files else ""
        parts.append("改动 " + "、".join(dict.fromkeys(files[:max_files])) + more)
    parts += [f"提交「{a['target']}」" for a in actions if a["kind"] == "commit"]
    parts += [a["target"] for a in actions if a["kind"] in ("command", "tool")]
    return "；".join(parts)
