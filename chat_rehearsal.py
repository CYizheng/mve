"""私聊演练台：不开 QQ、不等真人，直接看它对一串话怎么答。

用途是调人格。真聊一轮要等人发消息，改一个词验证一次要几分钟；
这里一次跑完一整段对话，几秒出结果。

    python chat_rehearsal.py                 # 用内置的一段对话
    python chat_rehearsal.py -m "今天被骂了"  # 只测一句
    python chat_rehearsal.py -f my.txt        # 一行一句，从文件读
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools" / "pylibs"))

import mve  # noqa: E402

# 一段真对话。不是问卷：有情绪、有跳跃、有没头没尾的话。
DEFAULT = [
    "在吗",
    "今天被我导骂了一顿",
    "他说我这个东西做了三个月还是这样",
    "唉 算了 不说了",
    "你平时几点睡",
    "我昨天四点才睡",
    "你说人是不是得认命",
]


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("-m", "--message", action="append", default=[])
    ap.add_argument("-f", "--file")
    ap.add_argument("--temp", type=float, default=0.95)
    a = ap.parse_args()

    if a.file:
        lines = [x.strip() for x in Path(a.file).read_text(encoding="utf-8").splitlines()]
        script = [x for x in lines if x and not x.startswith("#")]
    elif a.message:
        script = a.message
    else:
        script = DEFAULT

    mve.load_env()
    keys = mve.load_keys()
    mve.export_platform_keys(keys)
    llm = mve.LLM(keys)
    persona = mve.load_persona()
    name = os.environ.get("PERSONA_NAME", "娄熠晧")

    said: list[str] = []
    print(f"模型 {llm.model}   人设 {len(persona)} 字\n")

    for turn, msg in enumerate(script, 1):
        cands = [{"uri": f"chat://{turn}", "author": "对方", "text": msg,
                  "ts": mve.now_iso()}]
        system = mve.SYSTEM_TMPL.format(
            name=name, persona=persona, clock=__import__('datetime').datetime.now().strftime("%H:%M"),
            scene=mve.SCENE["chat"],
            progress=mve.PROGRESS["chat"].format(said=0, left=99),
            rules=mve.RULES["chat"])
        user = mve.USER_TMPL.format(
            n=1, posts=mve.render_posts(cands, "chat"),
            recent="\n".join(f"· {s}" for s in said[-6:]) or "（还没说过什么）",
            histories="", lingering="")

        rec = mve.parse_decision(llm.chat(system, user, temperature=a.temp))
        text = rec.get("text", "")
        act = rec.get("action")
        print(f"对方：{msg}")
        if act == "silent":
            print(f"  （不回）  {rec.get('reason', '')[:60]}")
        else:
            for line in text.splitlines():
                if line.strip():
                    print(f"  他：{line.strip()}   [{len(line.strip())}字]")
            print(f"  ··· {rec.get('reason', '')[:60]}")
            said.extend(x.strip() for x in text.splitlines() if x.strip())
        print()

    total_in, total_out = llm.tin, llm.tout
    print(f"用量  输入 {total_in:,}  输出 {total_out:,}")


if __name__ == "__main__":
    main()
