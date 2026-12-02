#!/usr/bin/env python3
"""
手机连接向导。等你到手机前时跑这个，一条命令完成配对 + 连接 + 初始化。

  python connect_phone.py

它会依次问你要：
  1. 配对端口（手机上「使用配对码配对设备」弹窗里那个）
  2. 6 位配对码
  3. 连接端口（「无线调试」主页面那个）

两个端口不一样，别填同一个。
"""
from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
ADB = ROOT / "tools" / "platform-tools" / "adb.exe"
LIBS = ROOT / "tools" / "pylibs"


def run(*args, timeout=60):
    r = subprocess.run(args, capture_output=True, timeout=timeout)
    return r.returncode, (r.stdout + r.stderr).decode("utf-8", errors="replace").strip()


def adb(*args, timeout=60):
    return run(str(ADB), *args, timeout=timeout)


def devices() -> list[str]:
    code, out = adb("devices")
    return [l.split("\t")[0] for l in out.splitlines()
            if "\t" in l and "List of devices" not in l]


def main() -> None:
    if not ADB.exists():
        sys.exit(f"找不到 adb：{ADB}")

    print("=" * 60)
    print("手机连接向导")
    print("=" * 60)
    print("手机上先做好：")
    print("  · 和电脑连同一个 WiFi")
    print("  · 开发者选项 → 无线调试 → 打开")
    print()

    ip = input("手机 IP（如 192.168.1.23）：").strip()
    if not ip:
        sys.exit("没填 IP")

    pair_port = input("配对端口（配对弹窗里的，如 37123）：").strip()
    code = input("6 位配对码：").strip()

    print(f"\n[1/4] 配对 {ip}:{pair_port} …")
    rc, out = adb("pair", f"{ip}:{pair_port}", code, timeout=60)
    print("   " + out.replace("\n", "\n   "))
    if "Successfully paired" not in out and rc != 0:
        print("   配对没成功。检查：IP 对不对、配对码有没有过期（5 分钟）、"
              "手机和电脑是不是同一个 WiFi。")

    conn_port = input("\n连接端口（「无线调试」主页面上那个，如 43211）：").strip()
    print(f"\n[2/4] 连接 {ip}:{conn_port} …")
    rc, out = adb("connect", f"{ip}:{conn_port}", timeout=30)
    print("   " + out.replace("\n", "\n   "))

    print("\n[3/4] 等待设备就绪 …")
    for _ in range(10):
        ds = devices()
        if ds:
            print(f"   在线：{', '.join(ds)}")
            break
        time.sleep(1)
    else:
        sys.exit("   设备一直没上线，看手机上的无线调试是否还开着")

    print("\n[4/4] 初始化 atx-agent …")
    env = os.environ.copy()
    if LIBS.exists():
        env["PYTHONPATH"] = str(LIBS) + os.pathsep + env.get("PYTHONPATH", "")
    rc, out = run(sys.executable, "-m", "uiautomator2", "init", timeout=300)
    tail = "\n   ".join(out.splitlines()[-6:])
    print("   " + (tail or "(无输出)"))

    print("\n验证：")
    env["ANDROID_SERIAL"] = devices()[0] if devices() else ""
    rc, out = run(sys.executable, str(ROOT / "android_probe.py"), "--info", timeout=60)
    print("   " + out.replace("\n", "\n   "))

    print()
    print("=" * 60)
    print("下一步：把 App 切到前台，然后")
    print("   python android_probe.py --dump     看它读到了什么")
    print("   python android_probe.py --posts    看能不能聚成帖子")
    print("=" * 60)


if __name__ == "__main__":
    main()
