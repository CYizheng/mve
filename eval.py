#!/usr/bin/env python3
"""
人格体检。跑一轮固定数据，产出一张可对比的表。

改 prompt / 换模型之后跑一次，看四个数：沉默率、回垃圾帖数、重复度、reason 唯一率。

  python eval.py                          # 默认 10 轮，real.json，预算 3
  python eval.py --rounds 20 --budget 5
  python eval.py --feed sample.json       # 换一份数据
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import subprocess
import sys
from datetime import datetime
from difflib import SequenceMatcher
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DB = ROOT / "state.db"


def load_noise(feed_name: str) -> dict[str, bool]:
    p = ROOT / "feed" / feed_name
    posts = json.loads(p.read_text(encoding="utf-8"))
    return {x["uri"]: bool(x.get("noise")) for x in posts}


def run(rounds: int, feed: str, budget: int, limit: int) -> tuple[int, str]:
    env = os.environ.copy()
    env["FEED_FILE"] = feed
    env["DAILY_BUDGET"] = str(budget)
    cmd = [sys.executable, str(ROOT / "mve.py"), "--rounds", str(rounds),
           "--limit", str(limit), "--interval", "0.15", "--reset"]
    r = subprocess.run(cmd, cwd=ROOT, env=env, capture_output=True, timeout=1200)
    return r.returncode, (r.stdout + r.stderr).decode("utf-8", "replace")


def dup_score(texts: list[str]) -> float:
    """每条回复与它之前所有回复的最大相似度，取平均。越高越像复读。"""
    if len(texts) < 2:
        return 0.0
    out = []
    for i, t in enumerate(texts):
        prior = texts[:i]
        if not prior:
            continue
        out.append(max(SequenceMatcher(None, t, p).ratio() for p in prior))
    return sum(out) / len(out) if out else 0.0


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--rounds", type=int, default=30)
    ap.add_argument("--feed", default="real.json")
    ap.add_argument("--budget", type=int, default=3)
    ap.add_argument("--limit", type=int, default=1,
                    help="每轮看几条；默认 1，模拟刷一下看到一条")
    a = ap.parse_args()

    rc, log = run(a.rounds, a.feed, a.budget, a.limit)
    if rc != 0:
        print(log[-1500:])
        sys.exit(rc)

    noise = load_noise(a.feed)
    c = sqlite3.connect(DB)
    rows = c.execute(
        "SELECT action, target, out_text, reason, tin, tout, kind, ts FROM events ORDER BY id"
    ).fetchall()

    total = len(rows)
    spoke = [r for r in rows if r[0] in ("reply", "post")]
    silent = [r for r in rows if r[0] == "silent"]
    natural = [r for r in silent if "用完了" not in (r[3] or "")]
    capped = len(silent) - len(natural)

    texts = [r[2] for r in spoke if r[2]]
    judged = [r for r in rows if r[6] != "skipped"]
    reasons = [r[3] for r in judged if r[3]]
    hit_noise = sum(1 for r in spoke if noise.get(r[1] or "", False))
    hit_good = sum(1 for r in spoke if (r[1] or "") in noise and not noise[r[1]])
    tin = sum(r[4] or 0 for r in rows)
    tout = sum(r[5] or 0 for r in rows)

    pct = lambda x, n: f"{x/n:.0%}" if n else "-"  # noqa: E731
    print("\n================ 人格体检 ================")
    print(f"数据            {a.feed}   预算 {a.budget} 次/天   轮次 {total}   每轮 {a.limit} 条")
    print(f"回复            {len(spoke):>3}   ({pct(len(spoke), total)})")
    print(f"沉默            {len(silent):>3}   ({pct(len(silent), total)})")
    print(f"  自己判断的      {len(natural):>3}")
    print(f"  额度用尽        {capped:>3}")
    print()
    print("判断力")
    flag = "ok" if hit_noise == 0 else ("注意" if hit_noise <= 1 else "偏差")
    print(f"  回了垃圾帖      {hit_noise} / {len(spoke)}      {flag}")
    print(f"  回了优质帖      {hit_good} / {len(spoke)}")
    print()
    print("文本")
    d = dup_score(texts)
    print(f"  重复度          {d:.2f}          " + ("ok" if d < 0.4 else "偏高，开始复读"))
    uq = len(set(reasons)) / len(reasons) if reasons else 0
    print(f"  reason 唯一率   {uq:.0%}  (基于 {len(reasons)} 次真判断)  " + ("ok" if uq > 0.7 else "偏低，判断在模板化"))
    print()
    print(f"成本            输入 {tin:,}  输出 {tout:,} tokens")
    print("==========================================")

    out = {
        "ts": datetime.now().isoformat(timespec="seconds"),
        "feed": a.feed, "rounds": total, "budget": a.budget,
        "reply": len(spoke), "silent": len(silent),
        "natural_silent": len(natural), "capped": capped,
        "hit_noise": hit_noise, "hit_good": hit_good,
        "dup": round(d, 3), "reason_unique": round(uq, 3),
        "tin": tin, "tout": tout,
    }
    p = ROOT / "runs" / "evals.jsonl"
    p.parent.mkdir(exist_ok=True)
    with p.open("a", encoding="utf-8") as f:
        f.write(json.dumps(out, ensure_ascii=False) + "\n")
    print(f"已存档 → runs/evals.jsonl")


if __name__ == "__main__":
    main()
