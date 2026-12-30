#!/usr/bin/env python3
"""获取 QQ 本地数据库 key（用户本人执行的一步）。

这一步会：
1. 请用户退出桌面 QQ，克隆一份 QQ 副本并 ad-hoc 重签（原版 /Applications/QQ.app 不动）；
2. 打开副本，等用户用手机扫码登录；
3. 在登录瞬间从 QQ 进程里抓出数据库 key，存进 macOS 钥匙串（service
   ``memlog-qq-db-key``、account ``qq``），不打印明文；
4. 用真实数据库校验 key 能否解密，成功后清理副本和临时软链接。

给 agent 的说明：这是**用户本人操作**的一步。agent 可以在用户同意后帮忙启动脚本，
但扫码必须用户本人；如果 agent 出于原则不愿意执行获取密钥的命令，把这条命令原样
交给用户即可，不影响安装的其他步骤。``--check`` 只做只读检查，不抓取。

风险：非官方做法，可能违反 QQ 服务条款；QQ 升级后可能失效。用户自行决定是否使用。
"""
from __future__ import annotations

import argparse
import os
import shutil
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))          # -I 模式不会自动把脚本目录加入 sys.path

import db                              # noqa: E402
from capture import core               # noqa: E402

REPO = HERE.parents[1]
CAP_DIR = core.CAP_DIR
KEYCHAIN_SERVICE = core.KEYCHAIN_SERVICE
KEYCHAIN_ACCOUNT = core.KEYCHAIN_ACCOUNT
KNOWN_VERSIONS = ("7.0.2 (53644)",)
MIN_FREE_GB = 4.0

BANNER = """============================================================
  QQ 数据库 key 获取
============================================================
· 这一步需要你本人操作：退出 QQ → 副本窗口扫码登录一次；
· 只读取本机 QQ 数据，不改聊天记录、不改 /Applications/QQ.app；
· key 只存 macOS 钥匙串，不打印明文；
· 非官方做法，可能违反 QQ 服务条款，QQ 升级后可能失效，风险自负。
"""

NEXT_STEPS = """接下来（agent 或你本人）：
  .venv/bin/memlog source qqdb on
  .venv/bin/memlog once qqdb
然后在白名单文件里勾选要采集的 QQ 群 / 私聊（和 Slack 一样）。
"""


class UI:
    def say(self, msg: str = "") -> None:
        print(msg, flush=True)

    def ask(self, prompt: str, default: str = "") -> str:
        tip = f" [{default}]" if default != "" else ""
        try:
            raw = input(f"{prompt}{tip} ").strip()
        except EOFError:
            return default
        return raw if raw else default

    def ask_yes_no(self, prompt: str, default: bool = True) -> bool:
        tip = "Y/n" if default else "y/N"
        try:
            raw = input(f"{prompt} [{tip}] ").strip().lower()
        except EOFError:
            return default
        if not raw:
            return default
        return raw in ("y", "yes", "是", "好", "1")


def qq_version() -> str:
    """读 /Applications/QQ.app 的版本号，只用于提示（不参与抓取逻辑）。"""
    import plistlib
    try:
        with open("/Applications/QQ.app/Contents/Info.plist", "rb") as f:
            info = plistlib.load(f)
        short = info.get("CFBundleShortVersionString") or "?"
        build = info.get("CFBundleVersion") or "?"
        return f"{short} ({build})"
    except (OSError, ValueError):
        return "未知"


def dependency_problem() -> str | None:
    """解密校验需要 sqlcipher3；没装就返回安装步骤，装好了返回 None。"""
    try:
        import sqlcipher3  # noqa: F401
        return None
    except Exception:
        return ("还没装读加密库的依赖：\n"
                "  brew install sqlcipher\n"
                "  PKG_CONFIG_PATH=/opt/homebrew/opt/sqlcipher/lib/pkgconfig "
                ".venv/bin/pip install -e '.[sqlcipher]'\n"
                "装好后再运行本脚本。")


def free_space_ok() -> bool:
    try:
        st = shutil.disk_usage(str(CAP_DIR if CAP_DIR.exists() else Path.home()))
        return st.free / (1 << 30) >= MIN_FREE_GB
    except OSError:
        return True


def verify(account: Path, key: str, ui: UI) -> bool:
    """把当前数据库临时剥头复制一份，用 key 打开验证；失败返回 False。"""
    live = account / "nt_db" / "nt_msg.db"
    if not live.is_file():
        ui.say(f"找不到 {live}")
        return False
    tmp = Path(tempfile.mkdtemp(prefix="qq-keycheck-"))
    clean = tmp / "check.db"
    try:
        ui.say("正在校验：临时复制一份数据库（约 1.7GB，几十秒）…")
        db.strip_copy(live, clean)
        conn = db.open_encrypted(clean, key)
        try:
            conn.execute("SELECT count(*) FROM sqlite_master").fetchone()
        finally:
            conn.close()
        return True
    except ImportError:
        raise
    except Exception:
        return False
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def check(ui: UI, account: Path) -> int:
    """只读检查：给用户 / agent 看当前 key 状态，不退出 QQ、不抓取。"""
    ui.say("检查模式：只读取钥匙串和数据库，不会退出 QQ、不会抓取。")
    if not core.keychain_has_key():
        ui.say("钥匙串里还没有 QQ 数据库 key。")
        ui.say("请运行下面的命令获取（需要你本人操作）：")
        ui.say("  .venv/bin/python plugins/qqdb/get_key.py")
        return 1
    problem = dependency_problem()
    if problem:
        ui.say(problem)
        return 2
    try:
        key = db.key()
    except Exception as e:
        ui.say(f"钥匙串里有记录，但读不出来：{e}")
        return 2
    if verify(account, key, ui):
        ui.say("key 可用：当前数据库能正常解密。")
        return 0
    ui.say("钥匙串里有 key，但解不开当前数据库。")
    ui.say("（QQ 升级 / 重装 / 重新登录后 key 会变，这是正常现象。）")
    ui.say("重新运行本脚本可以抓一次新 key：")
    ui.say("  .venv/bin/python plugins/qqdb/get_key.py")
    return 1


def _confirm(ui: UI, args) -> bool:
    if args.yes:
        return True
    ui.say("")
    ui.say("请确认：这一步会退出 QQ，并打开一个 QQ 副本让你扫码登录。")
    try:
        answer = input("确认继续请只输入 yes 三个字母：").strip()
    except EOFError:
        return False
    return answer == "yes"


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="获取 QQ 本地数据库 key 并存入钥匙串")
    ap.add_argument("--check", action="store_true",
                    help="只检查 key 状态（只读，不退出 QQ、不抓取）")
    ap.add_argument("--force", action="store_true", help="即使已有可用 key 也重新抓取")
    ap.add_argument("--yes", action="store_true", help="跳过确认（扫码仍必须你本人）")
    args = ap.parse_args(argv)

    ui = UI()
    ui.say(BANNER)
    if sys.platform != "darwin":
        ui.say("这个步骤目前只支持 macOS。")
        return 2

    account = db.account_dir()
    if account is None:
        ui.say("找不到 QQ 数据目录。请先打开并登录一次桌面 QQ，再运行本脚本。")
        return 2

    if args.check:
        return check(ui, account)

    if not _confirm(ui, args):
        ui.say("已取消。")
        return 130

    # 已有可用 key 时不用重抓
    if core.keychain_has_key() and not args.force:
        problem = dependency_problem()
        if not problem:
            try:
                existing = db.key()
                if verify(account, existing, ui):
                    ui.say("")
                    ui.say("钥匙串里的 key 已经可用，不需要重新抓取。")
                    ui.say(NEXT_STEPS)
                    return 0
            except Exception:
                pass
            ui.say("现有 key 解不开当前数据库，将重新抓取。")
        else:
            ui.say(problem)
            return 2

    problem = dependency_problem()
    if problem:                      # 抓取本身不依赖 sqlcipher，但校验依赖
        ui.say(problem)
        return 2
    if not free_space_ok():
        ui.say(f"磁盘空间不足（校验需要临时复制一份数据库，至少 {MIN_FREE_GB:.0f}GB 可用）。")
        return 2

    version = qq_version()
    ui.say(f"检测到 QQ 版本：{version}")
    if version not in KNOWN_VERSIONS:
        ui.say("提示：本工具只在 QQ 7.0.2 (53644) 上验证过。你的版本可能不同；")
        ui.say("      如果最后校验失败，需要调整 plugins/qqdb/db.py 里的解密参数。")
    ui.say("")

    try:
        core.capture(ui, account)
    except core.Failure as e:
        ui.say("")
        ui.say(f"出错了：{e}")
        ui.say("可以重新运行本脚本再试一次。")
        return 1

    try:
        key = db.key()
    except Exception as e:
        ui.say("")
        ui.say(f"钥匙串里没读到刚抓到的 key：{e}")
        return 2
    ui.say("")
    ok = verify(account, key, ui)
    if not ok:
        ui.say("")
        ui.say("抓到了 key，但用当前解密参数打不开数据库。")
        ui.say("key 已经存进钥匙串；这通常是 QQ 版本不同、解密参数不匹配导致的。")
        ui.say("请把 QQ 版本和 plugins/qqdb/README 的情况反馈给维护者，或按 README 调 db.py 参数。")
        return 3

    ui.say("")
    ui.say("完成：key 已保存进钥匙串，并验证可以解开当前数据库。")
    ui.say(NEXT_STEPS)
    return 0


if __name__ == "__main__":
    sys.exit(main())
