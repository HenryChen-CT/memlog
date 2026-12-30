"""memlog OSS 一键更新 CLI 子命令入口（仅通过 oss/overlay + oss/patches 接入公开版）。"""
from __future__ import annotations

import json
import sys
from pathlib import Path

from memlog import git_update, paths, updater


def _print_blocks(blocks: list[dict]) -> None:
    for b in blocks:
        print(f"❌ [{b.get('code')}] {b.get('message')}")
        for d in b.get("details") or []:
            print(f"   - {d}")
        if b.get("migration_hint"):
            print(f"   指引：{b['migration_hint']}")


def run_update_cli(args) -> int:
    as_json = bool(getattr(args, "json", False))
    action = getattr(args, "action", "check")

    if action == "check":
        res = git_update.check() if git_update.applies() else updater.check_for_updates()
        if as_json:
            print(json.dumps(res, ensure_ascii=False))
        else:
            st = res.get("status")
            if st == "up_to_date":
                print(f"✅ {res.get('message')}")
            elif st == "available":
                u = res["update"]
                print(f"⬆️  发现新版本：v{res['current_version']} → v{u['version']}")
                print(f"   发布说明：{u['release_notes_url']}")
                cli = r".venv\Scripts\memlog" if sys.platform == "win32" else ".venv/bin/memlog"
                print(f"   确认执行请运行：{cli} update apply")
            elif st == "blocked":
                print(f"⚠️  当前版本 v{res.get('current_version')} 无法一键更新：")
                _print_blocks(res.get("blocks") or [])
            else:
                print(f"❌ {res.get('message')}")
        return 0 if res.get("status") in ("up_to_date", "available") else 1

    if action == "apply":
        pause_to_update = bool(getattr(args, "pause_to_update", False))
        if git_update.applies():
            res = git_update.apply()
        else:
            res = updater.apply_update(pause_to_update=pause_to_update)
            if (
                not pause_to_update
                and not as_json
                and res.get("status") == "blocked"
                and updater.is_only_active_task_blocked(res.get("blocks") or [])
                and sys.stdin.isatty()
            ):
                print("⚠️  后台当前有活跃采集/整理任务，已暂时拦截更新：")
                _print_blocks(res.get("blocks") or [])
                try:
                    ans = input("是否临时暂停新采集、等待当前任务结束后继续更新（完成后自动恢复）？[y/N] ").strip().lower()
                except EOFError:
                    ans = ""
                if ans in ("y", "yes"):
                    res = updater.apply_update(pause_to_update=True)
        if as_json:
            print(json.dumps(res, ensure_ascii=False))
        else:
            st = res.get("status")
            if st == "updated":
                print(f"✅ 已更新：v{res['previous_version']} → v{res['new_version']}")
                print(f"   {'数据库备份' if res.get('previous_commit') else '旧版备份'}：{res['backup_path']}")
                if res.get("preserved_plugins"):
                    print(f"   已平滑保留已启用插件：{', '.join(res['preserved_plugins'])}")
                if res.get("restart_needed"):
                    print("   核心是在前台运行的，请重启 memlog run 才会用上新版")
            elif st == "up_to_date":
                print(f"✅ {res.get('message')}")
            elif st == "blocked":
                print("⚠️  已拦截更新（未修改任何文件）：")
                if res.get("blocks"):
                    _print_blocks(res["blocks"])
                    if updater.is_only_active_task_blocked(res["blocks"]):
                        cli = r".venv\Scripts\memlog" if sys.platform == "win32" else ".venv/bin/memlog"
                        print(f"   提示：可运行 `{cli} update apply --pause-to-update` 自动暂停采集并在更新后恢复。")
                elif res.get("message"):
                    print(f"❌ {res['message']}")
            else:
                rb = "（已自动回滚到旧版）" if res.get("rolled_back") else ""
                print(f"❌ 更新失败{rb}：{res.get('message')}")
        return 0 if res.get("status") in ("updated", "up_to_date") else 1

    if action == "rollback":
        bpath = Path(args.backup) if getattr(args, "backup", None) else updater.latest_backup_dir()
        if bpath is None:
            res = {"status": "error", "code": "no_backup", "message": "未找到可回滚的备份目录。"}
            if as_json:
                print(json.dumps(res, ensure_ascii=False))
            else:
                print(f"❌ {res['message']}")
            return 1
        try:
            with updater.UpdateLock():
                res = updater.rollback_from_backup(bpath)
        except updater.UpdateError as e:
            res = {"status": "error", "code": e.code, "message": e.message}
            if as_json:
                print(json.dumps(res, ensure_ascii=False))
            else:
                print(f"❌ {e.message}")
            return 1
        if as_json:
            print(json.dumps(res, ensure_ascii=False))
        else:
            print(f"✅ 已回滚到 v{res['restored_version']}（来源：{res['backup_path']}）")
        return 0

    if action == "notice":
        if getattr(args, "dismiss", False):
            updater.dismiss_update_state()
            notice = None
            state = None
        else:
            notice = updater.read_post_update_notice()
            state = updater.read_update_state()
        if as_json:
            print(json.dumps({"notice": notice, "state": state}, ensure_ascii=False))
        elif notice:
            print(f"已从 v{notice['previous_version']} 更新到 v{notice['new_version']}（备份：{notice['backup_path']}）")
        elif state and state.get("status") not in (None, "running"):
            print(f"上次更新结果 [{state.get('status')}]：{state.get('message') or ''}")
        return 0

    print(f"未知操作：{action}", file=sys.stderr)
    return 2
