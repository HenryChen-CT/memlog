"""加载 / 卸载读取程序的 LaunchAgent（暂停采集时用）。只处理已经安装的。"""
import os
import subprocess
import sys
from pathlib import Path

SENSORS = ("com.memlog.sensor.qq", "com.memlog.sensor.screen")
AGENTS_DIR = Path.home() / "Library/LaunchAgents"


class Sensors:
    def _launchctl(self, verb: str, label: str) -> None:
        if sys.platform != "darwin":
            return
        plist = AGENTS_DIR / f"{label}.plist"
        if plist.exists():
            subprocess.run(["launchctl", verb, f"gui/{os.getuid()}", str(plist)], check=False, capture_output=True)

    def stop(self, labels=None) -> None:
        """labels 为空时卸载全部（暂停采集）；否则只卸载这些（菜单栏停用某个源）。"""
        for label in labels if labels is not None else SENSORS:
            self._launchctl("bootout", label)

    def start(self, labels=None) -> None:
        for label in labels if labels is not None else SENSORS:
            self._launchctl("bootstrap", label)
