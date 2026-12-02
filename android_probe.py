#!/usr/bin/env python3
"""
手机端探测工具。先确认「连得上、看得见」，再谈让它说话。

  python android_probe.py --check        检查 adb / uiautomator2 / 设备连接
  python android_probe.py --info         设备型号、系统版本、当前前台 App
  python android_probe.py --dump         抓当前屏幕所有文本（带坐标）
  python android_probe.py --watch 5      每 5 秒抓一次，看屏幕怎么变
  python android_probe.py --posts        把屏幕文本聚成「帖子」的样子

前提：手机开「开发者选项 → 无线调试」，电脑执行
  tools/platform-tools/adb.exe pair <IP>:<端口>
  tools/platform-tools/adb.exe connect <IP>:<端口>
"""
from __future__ import annotations

import argparse
import hashlib
import os
import re
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent

# uiautomator2 装在项目内（tools/pylibs），不进全局 site-packages
_LIBS = ROOT / "tools" / "pylibs"
if _LIBS.exists() and str(_LIBS) not in sys.path:
    sys.path.insert(0, str(_LIBS))


def _usable(pt_dir: Path) -> bool:
    """同目录必须有非空的 AdbWinApi.dll，否则 adb 跑起来只会 exit 127。"""
    adb = pt_dir / "adb.exe"
    dll = pt_dir / "AdbWinApi.dll"
    try:
        return (adb.stat().st_size > 5_000_000
                and dll.exists() and dll.stat().st_size > 50_000)
    except OSError:
        return False


def find_adb() -> Path | None:
    """按顺序找 adb：PATH → 项目内固定位置 → 任意可用副本。"""
    import shutil

    p = shutil.which("adb")
    if p and _usable(Path(p).parent):
        return Path(p)
    fixed = ROOT / "tools" / "platform-tools" / "adb.exe"
    if fixed.exists() and _usable(fixed.parent):
        return fixed
    bases = [ROOT / "tools",
             Path(os.environ.get("LOCALAPPDATA", "")) / "Microsoft" / "WinGet" / "Packages"]
    for base in bases:
        if not base.exists():
            continue
        for hit in base.rglob("adb.exe"):
            if _usable(hit.parent):
                return hit
    return None


ADB = find_adb()

# 屏幕上这些不是内容，是 UI 噪音
NOISE = re.compile(
    r"^(首页|发现|发布|消息|我|关注|推荐|视频|直播|搜索|返回|更多|分享|收藏|评论|点赞|"
    r"已关注|关注你|回复|发送|取消|确定|完成|编辑|设置|通知|私信|购物|团购|"
    r"\d+|[0-9.]+万?|[0-9]+:[0-9]+|刚刚|\d+分钟前|\d+小时前|\d+天前|\d+-\d+)$"
)


def sh(*args, timeout=20):
    r = subprocess.run(args, capture_output=True, timeout=timeout)
    return (r.stdout + r.stderr).decode("utf-8", errors="replace").strip()


def adb(*args):
    if ADB is None:
        sys.exit("找不到 adb。装一个：winget install Google.PlatformTools")
    return sh(str(ADB), *args)


def check() -> bool:
    ok = True
    if ADB is None:
        print("adb        : 找不到")
        print("  → winget install Google.PlatformTools")
        return False
    print(f"adb        : {ADB}")
    print(f"adb version: {(adb('version').splitlines() or ['?'])[0]}")
    devs = adb("devices")
    # 真设备行形如 "192.168.1.5:37123\tdevice"，daemon 的启动提示不算
    lines = [l for l in devs.splitlines()
             if "\t" in l and "List of devices" not in l]
    print(f"设备       : {len(lines)} 台")
    for l in lines:
        serial, _, state = l.partition("\t")
        print(f"  {serial}  [{state.strip()}]")
    if not lines:
        ok = False
        print("  → 没有设备。手机上开「无线调试」，然后：")
        print("     adb pair 192.168.x.x:xxxxx      （配对码在手机上）")
        print("     adb connect 192.168.x.x:xxxxx")
    try:
        import uiautomator2  # noqa: F401
        print("uiautomator2: 已安装")
    except ImportError:
        ok = False
        print("uiautomator2: 未安装 → pip install uiautomator2")
    return ok


def connect():
    import uiautomator2 as u2

    serial = os.environ.get("ANDROID_SERIAL", "").strip()
    try:
        d = u2.connect(serial) if serial else u2.connect()
        d.info  # 触发一次真实通信
        return d
    except Exception as e:
        sys.exit(f"连不上设备：{e}\n先跑 --check，确认 adb devices 里有设备")


def info(d) -> None:
    i = d.info
    print(f"型号      : {i.get('productName', '?')}")
    print(f"品牌      : {i.get('brand', '?')}")
    print(f"Android   : {i.get('version', '?')}  SDK {i.get('sdkInt', '?')}")
    print(f"屏幕      : {i.get('displayWidth')}x{i.get('displayHeight')}")
    print(f"电量      : {d.battery_info.get('level', '?')}%  温度 {d.battery_info.get('temperature', '?')}")
    cur = d.app_current()
    print(f"前台 App  : {cur.get('package', '?')} / {cur.get('activity', '?')[:60]}")
    print(f"屏幕状态  : {'亮' if d.info.get('screenOn') else '灭'}")


def texts(d) -> list[dict]:
    import xml.etree.ElementTree as ET

    xml = d.dump_hierarchy(compressed=False)
    root = ET.fromstring(xml)
    out = []
    for node in root.iter():
        t = (node.get("text") or node.get("content-desc") or "").strip()
        if not t:
            continue
        m = re.match(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]", node.get("bounds", ""))
        y = int(m.group(2)) if m else 0
        x = int(m.group(1)) if m else 0
        cls = (node.get("class") or "").split(".")[-1]
        out.append({"text": t, "x": x, "y": y, "cls": cls})
    out.sort(key=lambda n: (n["y"], n["x"]))
    return out


def dump(d) -> None:
    for n in texts(d):
        print(f"  y={n['y']:>5}  x={n['x']:>4}  [{n['cls']:<12}] {n['text'][:80]}")


def posts(d, min_len=8) -> list[dict]:
    """把屏幕文本聚成「帖子」。没有 API 只能这样：按 y 聚块，去掉 UI 噪音。"""
    nodes = texts(d)
    groups: list[list[dict]] = []
    last_y = -999
    for n in nodes:
        if NOISE.match(n["text"]) or len(n["text"]) < min_len:
            continue
        if n["y"] - last_y > 220 and groups:      # 间隔够大 = 新的一块
            groups.append([])
        if not groups:
            groups.append([])
        groups[-1].append(n)
        last_y = n["y"]
    out = []
    for g in groups:
        body = " ".join(x["text"] for x in g)
        if len(body) < min_len:
            continue
        out.append({
            "uri": "android://" + hashlib.md5(body.encode()).hexdigest()[:16],
            "author": "?",
            "text": body[:400],
            "at": "",
        })
    return out


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--info", action="store_true")
    ap.add_argument("--dump", action="store_true")
    ap.add_argument("--posts", action="store_true")
    ap.add_argument("--watch", type=float, default=0)
    a = ap.parse_args()

    if a.check:
        ok = check()
        sys.exit(0 if ok else 1)

    d = connect()

    if a.info:
        info(d)
    elif a.dump:
        dump(d)
    elif a.posts:
        ps = posts(d)
        print(f"聚出 {len(ps)} 块：\n")
        for i, p in enumerate(ps, 1):
            print(f"{i}. [{p['uri'][-8:]}] {p['text'][:120]}")
    elif a.watch:
        while True:
            os.system("cls" if os.name == "nt" else "clear")
            print(time.strftime("%H:%M:%S"), d.app_current().get("package", ""))
            dump(d)
            time.sleep(a.watch)
    else:
        info(d)
        print()
        dump(d)


if __name__ == "__main__":
    main()
