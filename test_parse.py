#!/usr/bin/env python3
"""
无真机测试：给一段模拟的 Android UI 层级 XML，看能不能正确聚成「帖子」。

跑：python test_parse.py
"""
from __future__ import annotations

import sys
import xml.etree.ElementTree as ET
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import platforms  # noqa: E402

# 仿小红书首页：顶部 tab、三条笔记、点赞数、作者、底部 tab
UI = """<?xml version='1.0' encoding='UTF-8' standalone='yes' ?>
<hierarchy rotation="0">
  <node index="0" text="" class="android.widget.FrameLayout" bounds="[0,0][1080,2400]">
    <node text="发现" class="android.widget.TextView" bounds="[40,110][180,180]" />
    <node text="关注" class="android.widget.TextView" bounds="[400,110][540,180]" />
    <node text="附近" class="android.widget.TextView" bounds="[760,110][900,180]" />
    <node text="今天把《长日将尽》看完了，结尾那段读了三次还是没懂他为什么要回去。" class="android.widget.TextView" bounds="[40,300][1040,420]" />
    <node text="1.2万" class="android.widget.TextView" bounds="[40,440][140,490]" />
    <node text="changan.bsky" class="android.widget.TextView" bounds="[180,450][400,500]" />
    <node text="楼下新开的面馆汤头一般，但老板记得我上次点了什么。" class="android.widget.TextView" bounds="[40,700][1040,820]" />
    <node text="832" class="android.widget.TextView" bounds="[40,845][120,895]" />
    <node text="有人知道怎么把 PDF 里的表格导出来吗，试了三个工具都不行。" class="android.widget.TextView" bounds="[40,1100][1040,1220]" />
    <node text="收藏" class="android.widget.TextView" bounds="[900,1150][1000,1200]" />
    <node text="首页" class="android.widget.TextView" bounds="[40,2280][180,2350]" />
    <node text="购物" class="android.widget.TextView" bounds="[300,2280][440,2350]" />
    <node text="消息" class="android.widget.TextView" bounds="[560,2280][700,2350]" />
    <node text="我" class="android.widget.TextView" bounds="[820,2280][960,2350]" />
  </node>
</hierarchy>"""

# 多字噪音：出现在正文里就算漏过滤
NOISE_WORDS = ["发现", "关注", "附近", "首页", "购物", "消息", "收藏", "1.2万", "832"]
# 单字噪音：正文里本来就可能出现（"没懂我为什么要回去"），只能检查整条是否等于它
SINGLE_NOISE = ["我", "收藏"]
KEEP = ["长日将尽", "面馆", "表格"]


def parse(xml: str) -> list[dict]:
    import re

    root = ET.fromstring(xml)
    out = []
    for node in root.iter():
        t = (node.get("text") or node.get("content-desc") or "").strip()
        if not t:
            continue
        m = re.match(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]", node.get("bounds", ""))
        out.append({
            "text": t,
            "x": int(m.group(1)) if m else 0,
            "y": int(m.group(2)) if m else 0,
            "cls": (node.get("class") or "").split(".")[-1],
        })
    out.sort(key=lambda n: (n["y"], n["x"]))
    return out


def main() -> None:
    nodes = parse(UI)
    print(f"解析出 {len(nodes)} 个文本节点")
    for n in nodes:
        print(f"  y={n['y']:>5}  {n['text'][:36]}")

    posts = platforms.Android._cluster(nodes)
    print(f"\n聚成 {len(posts)} 条帖子：")
    for i, p in enumerate(posts, 1):
        print(f"  {i}. {p[:70]}")

    fails = []
    if len(posts) != 3:
        fails.append(f"期望 3 条，实际 {len(posts)} 条")
    joined = "\n".join(posts)
    for w in NOISE_WORDS:
        if w in joined:
            fails.append(f"UI 噪音「{w}」混进了帖子")
    for p in posts:
        if p.strip() in SINGLE_NOISE:
            fails.append(f"单字 UI 噪音「{p.strip()}」被当成了一条帖子")
    for w in KEEP:
        if w not in joined:
            fails.append(f"正文关键词「{w}」丢了")

    print()
    if fails:
        for f in fails:
            print("FAIL:", f)
        sys.exit(1)
    print("PASS  3 条正文完整，UI 噪音全部被过滤")


if __name__ == "__main__":
    main()
