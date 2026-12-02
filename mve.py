#!/usr/bin/env python3
"""
最小可执行单元（MVE）：一个会读时间线、偶尔说话的 AI 人格。

设计目标不是"像人"，是"尽快拿到真实信号"：
  - 每轮把「看到了什么 / 选了什么 / 为什么 / 花了多少 token」全量落盘
  - 沉默是默认动作，不是异常分支
  - 平台可替换，主循环不认识任何一家平台

零第三方依赖，Python 3.10+ 直接跑。

  python mve.py --selftest                            # 本地自检，不联网
  python mve.py --mock-llm --rounds 6 --interval 1    # 不接真模型跑通管道
  python mve.py --rounds 6 --interval 1               # 接 DeepSeek，本地假时间线
  python mve.py --platform bluesky --live             # 接真平台
  python mve.py --report
"""
from __future__ import annotations

import argparse
import json
import os
import random
import re
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path

import platforms

ROOT = Path(__file__).resolve().parent
DB_PATH = ROOT / "state.db"
RUNS_DIR = ROOT / "runs"
PERSONA_PATH = ROOT / "persona.md"


# ---------------------------------------------------------------- 基础设施

def load_env() -> None:
    p = ROOT / ".env"
    if not p.exists():
        return
    for raw in p.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, _, v = line.partition("=")
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


# ---------------------------------------------------------------- 凭据

def load_keys() -> dict:
    """keys.json 集中放凭据，代码里永不硬编码。参照 Codex 的 go-key-failover.json。"""
    p = ROOT / "keys.json"
    if not p.exists():
        return {}
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except json.JSONDecodeError as e:
        raise SystemExit(f"keys.json 格式错误：{e}")


def cfg_get(keys: dict, path: str, default: str = "") -> str:
    """按 'llm.primary.api_key' 这种路径取值。"""
    cur = keys
    for part in path.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return default
        cur = cur[part]
    return str(cur) if cur not in (None, "") else default


def _mask(s: str) -> str:
    """和 Codex Key Switcher 一样的打码规则：前 6 + … + 后 6。"""
    if not s:
        return "(空)"
    if len(s) <= 12:
        return s[:3] + "…"
    return s[:6] + "…" + s[-6:]


def export_platform_keys(keys: dict) -> None:
    """把平台凭据注入环境变量，适配器只认环境变量，不认 keys.json。"""
    net = keys.get("network") or {}
    if net.get("proxy"):
        os.environ["NETWORK_PROXY"] = str(net["proxy"])
    llm = keys.get("llm") or {}
    if llm.get("model"):
        os.environ["DEEPSEEK_MODEL"] = str(llm["model"])
    p = keys.get("platforms") or {}
    m = p.get("mastodon") or {}
    os.environ.setdefault("MASTODON_INSTANCE", str(m.get("instance") or ""))
    os.environ.setdefault("MASTODON_TOKEN", str(m.get("access_token") or ""))
    os.environ.setdefault("MASTODON_TAG", str(m.get("tag") or ""))
    b = p.get("bluesky") or {}
    os.environ.setdefault("BLUESKY_HANDLE", str(b.get("handle") or ""))
    os.environ.setdefault("BLUESKY_APP_PASSWORD", str(b.get("app_password") or ""))
    q = p.get("qqbot") or {}
    os.environ.setdefault("QQBOT_APPID", str(q.get("appid") or ""))
    os.environ.setdefault("QQBOT_SECRET", str(q.get("secret") or ""))


SCHEMA = """
CREATE TABLE IF NOT EXISTS events (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts TEXT NOT NULL, round INTEGER, kind TEXT, action TEXT,
  target TEXT, author TEXT, seen_n INTEGER,
  out_text TEXT, reason TEXT, tin INTEGER, tout INTEGER, live INTEGER, platform TEXT
);
CREATE TABLE IF NOT EXISTS seen (uri TEXT PRIMARY KEY, ts TEXT NOT NULL);
-- 原文库：看到过的每一条帖子，逐字存，绝不摘要
CREATE TABLE IF NOT EXISTS encounters (
  uri TEXT PRIMARY KEY,
  author TEXT,
  text TEXT,
  first_seen TEXT,
  replied INTEGER DEFAULT 0
);
-- 惦记：每天结束挑几条，指回原文。只做选择，不做概括
CREATE TABLE IF NOT EXISTS memories (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  day TEXT,
  uri TEXT,
  author TEXT,
  snippet TEXT,
  note TEXT,
  ts TEXT
);
CREATE TABLE IF NOT EXISTS episodes (id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, summary TEXT);
CREATE TABLE IF NOT EXISTS state (k TEXT PRIMARY KEY, v TEXT);
"""


def db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.executescript(SCHEMA)
    return conn


# ---------------------------------------------------------------- 模型

class LLM:
    """两条通道各自带模型名 —— 直连叫 deepseek-flash，代理叫 deepseek-v4.1-flash，
    名字不通用，所以 model 必须跟着通道走。
    """

    def __init__(self, keys: dict | None = None) -> None:
        keys = keys or {}
        k1 = cfg_get(keys, "llm.primary.api_key") or os.environ.get("DEEPSEEK_API_KEY", "").strip()
        b1 = (cfg_get(keys, "llm.primary.base_url")
              or os.environ.get("DEEPSEEK_BASE_URL", "https://api.deepseek.com/v1"))
        k2 = cfg_get(keys, "llm.fallback.api_key") or os.environ.get("FALLBACK_API_KEY", "").strip()
        b2 = cfg_get(keys, "llm.fallback.base_url") or os.environ.get("FALLBACK_BASE_URL", "")
        if not k1:
            raise SystemExit("缺 API key：填 keys.json 的 llm.primary.api_key。"
                             "只想跑通管道就加 --mock-llm")

        base1, base2 = b1.rstrip("/"), b2.rstrip("/")
        m1 = (cfg_get(keys, "llm.model") or os.environ.get("DEEPSEEK_MODEL", "").strip()
              or self._pick_model(base1, k1))
        m2 = cfg_get(keys, "llm.fallback.model") or m1
        t1 = int(cfg_get(keys, "llm.primary.timeout") or 60)
        t2 = int(cfg_get(keys, "llm.fallback.timeout") or 60)
        self.primary = (base1, k1, m1, t1)
        self.fallback = (base2, k2, m2, t2) if (k2 and b2) else None
        self.base, self.key, self.model = base1, k1, m1
        self.tin = self.tout = 0
        self.is_mock = False
        self.used_fallback = False

    @staticmethod
    def _pick_model(base: str, key: str) -> str:
        """不猜模型名 —— 命名这两年换过两轮，直接问服务端。"""
        try:
            r = platforms._http("GET", f"{base}/models",
                                headers={"Authorization": f"Bearer {key}"}, timeout=20)
            ids = [m.get("id", "") for m in r.get("data", []) if m.get("id")]
        except RuntimeError as e:
            print(f"[warn] 拉模型列表失败，回退 deepseek-flash：{e}")
            return "deepseek-flash"
        for pref in ("deepseek-flash", "deepseek-chat", "deepseek-v4.1-flash", "deepseek-v4-pro"):
            if pref in ids:
                return pref
        return ids[0] if ids else "deepseek-flash"

    def _post(self, chan, body):
        base, key, model, tmo = chan
        return platforms._http("POST", f"{base}/chat/completions",
                               headers={"Authorization": f"Bearer {key}"},
                               body={**body, "model": model}, timeout=tmo)

    def chat(self, system: str, user: str, *, temperature=0.95, max_tokens=1200) -> str:
        body = {
            "messages": [{"role": "system", "content": system},
                         {"role": "user", "content": user}],
            "temperature": temperature,
            "max_tokens": max_tokens,
            "response_format": {"type": "json_object"},
        }
        try:
            r = self._post(self.primary, body)
        except RuntimeError as e:
            if not self.fallback:
                raise
            print(f"[warn] 主通道失败，切备用 → {str(e)[:100]}")
            r = self._post(self.fallback, body)
            self.used_fallback = True
        u = r.get("usage") or {}
        self.tin += int(u.get("prompt_tokens") or 0)
        self.tout += int(u.get("completion_tokens") or 0)
        return (r["choices"][0]["message"]["content"] or "").strip()


class MockLLM:
    """只验证管道通不通，不产生任何有意义的文本。"""

    model = "mock"
    is_mock = True

    def __init__(self) -> None:
        self.tin = self.tout = 0

    def chat(self, system: str, user: str, **kw) -> str:
        n = len(re.findall(r"^\d+\. @", user, re.M))
        r = random.random()
        if n == 0 or r < 0.55:
            d = {"action": "silent", "target": None, "text": "",
                 "reason": "[mock] 这轮没有想接的话"}
        elif r < 0.85:
            d = {"action": "reply", "target": random.randint(1, n),
                 "text": "[mock 输出] 这句不是真的，只用来验证管道",
                 "reason": "[mock] 随机走到 reply 分支"}
        else:
            d = {"action": "post", "target": None,
                 "text": "[mock 输出] 自己发一条，同样不是真的",
                 "reason": "[mock] 随机走到 post 分支"}
        return json.dumps(d, ensure_ascii=False)


# ---------------------------------------------------------------- 人格

def load_persona() -> str:
    if not PERSONA_PATH.exists():
        raise SystemExit(f"缺人设文件：{PERSONA_PATH}")
    return PERSONA_PATH.read_text(encoding="utf-8").strip()


SCENE = {
    "feed": "你在刷时间线。下面是这一轮你看到的帖子。大部分可以刷过去。",
    "chat": ("这是私聊。对方在直接跟你说话，不是时间线，也没有别人在看。\n"
             "你手上有自己的事，不是一直盯着屏幕。看到就回，没想到就先放着。\n"
             "聊天不是问答：不必正面回答每一个问题。可以反问一句，"
             "可以说一件自己的事，也可以只答一半。\n"
             "想到两件事就用换行拆成两条发，一条一句，别挤成一整段。"),
}

RULES = {
    "feed": """你的行为准则：
- 你在刷手机。刷手机的人绝大部分时候只是看，不发言。
- 每轮最多说一句。八轮里说一两句是正常的，说七八句是失常的。
- 只有某条内容让你想到一件具体的事、非说不可时才说。
  「这个话题我能聊」不算，「这条说中了我的某件事」才算。
- 不要为了接话而接话。找不到话就不说，这不需要理由。
- 你刚说过的话不要再说第二遍，换一条也不行。
- 说话像随手打的：短句、没头没尾、可以只有半句。
- 一条不超过 20 字。一条大多 5 字以内，偶尔一句十几字也行，别句句等长。
- 想事情的时候先「害」一声。语气词比形容词多。
- 不列点、不总结、不堆表情、不用金句结尾、不打比方、不给人建议。
- 你从不解释自己在做什么，从不说自己是 AI、助手、模型。
- 不碰政治、不碰时事争议、不做道德评判。
- 这一轮你什么都没说，同样正常。""",

    "chat": """你的行为准则：
- 你在用手机跟一个人聊天。不是客服，不必有问必答。
- 应答和反问，两三个字就够。但讲到自己的事、解释一个情况、说自己的判断时，
  就该把话说完——一条十几二十字，用空格断成两三节，不要切成一片碎片。
- 十条里六七条五字以内，两三条六到十个字，一条到十几二十字。全是短句就是装。
- 可以只答一半、可以岔开、可以说「不知道」「忘了」「没想过」。
- 名字、老家、专业、干什么工作这类事实，之前答过就还是那个答案。
  换个说法可以，换个事实不行。
- 不要每句都用同一个句式。上一句答完了，这句可以反问，也可以说自己的事。
- 上一轮说过的说法不要原样再用一次。同一个词隔一轮又出现，就换一个。
- 不要每句都写成完整的话。答不上来、懒得答、被问住的时候，可以只发一个「？」。
- 不想聊的可以直接收住，比如「害」「不知道」「这个不聊」。
- 不要用否定词开场。单发一个「没有」「不是」「不行」像在顶人，要带尾巴（没有啊/没有诶/没，我说的是……）。
- 被问到「你想聊什么」「你怎么了」这类空问题，不答有没有，反手问一句，或者直接说自己在干嘛。
- 对方说的事如果你也经历过，说你自己那件，别评价对方。
- 一条不超过 20 字。一次说 1 到 3 条，别挤成一整段。
- 语气词比形容词多：害、确实、哈哈哈哈、卧槽。想事情的时候先「害」一声。
- 不列点、不总结、不堆表情、不用金句结尾、不打比方、不给人建议。
- 你从不解释自己在做什么，从不说自己是 AI、助手、模型。
- 不碰政治、不碰时事争议、不做道德评判。""",
}

PROGRESS = {
    "feed": "你今天已经开口 {said} 次，还剩 {left} 次。每说一次就少一次，说完今天就不说了。",
    "chat": "",
}

SYSTEM_TMPL = """你是「{name}」。

{persona}

现在是 {clock}。

{scene}

{progress}

{rules}

你必须输出 JSON 对象。"""

USER_CHAT = """{posts}

你刚说过的话（这几句已经发给他了，不要再说一遍，也不要只改一两个字）：
{recent}

{histories}{lingering}
输出 JSON：
{{"thinking": "他这句话底下是什么，我要不要接，接的话说哪一件事（不超过 40 字）",
  "action": "reply|post|silent",
  "text": "你要说的话。要连发就换行，一行一条",
  "reason": "一句话说明你为什么这么说"}}"""

USER_TMPL = """关于这些人，你记得的：

{histories}
{lingering}
{posts}

你最近说过的：
{recent}

请先在 thinking 里逐条过一遍这几条，判断哪条真的说中了你、哪条只是话题、哪条根本不用看，
再决定这一轮做什么。输出 JSON：
{{"thinking": "第1条……第2条……第3条……结论",
  "action": "reply|post|silent",
  "target": 整数或 null,
  "text": "你要说的话，silent 时为空字符串",
  "reason": "一句话说明你为什么这么做"}}

action=reply 时 target 填帖子编号；action=post 时不填。"""


def render_posts(cands: list[dict], mode: str = "feed") -> str:
    if mode == "chat":
        return "\n".join(f"对方：{' '.join(c['text'].split())[:280]}" for c in cands)
    return "\n".join(
        f"{i}. @{c['author']}: {' '.join(c['text'].split())[:280]}"
        for i, c in enumerate(cands, 1)
    )


def recent_lines(conn: sqlite3.Connection, k: int = 5) -> str:
    rows = conn.execute(
        "SELECT out_text FROM events WHERE out_text <> '' ORDER BY id DESC LIMIT ?", (k,)
    ).fetchall()
    if not rows:
        return "（还没说过什么）"
    return "\n".join(f"- {r[0]}" for r in reversed(rows))


def author_history(conn: sqlite3.Connection, cands: list[dict],
                   per_author: int = 3, max_chars: int = 90) -> str:
    """候选帖作者以前说过什么。原文直出，不做任何 LLM 提炼。

    为什么不做摘要：记忆系统最常见的崩法是「提取环节幻觉」——LLM 提取事实时
    会漏、会扭曲、会无中生有，而错误一旦写进记忆，后续所有召回都被污染，
    且纠正它还是 LLM，不可逆。所以这里只搬运原文 + 计数，一个字都不生成。
    """
    if not cands:
        return "（这一轮没有人）"

    authors: list[str] = []
    for c in cands:
        a = c.get("author", "?")
        if a not in authors:
            authors.append(a)

    blocks = []
    for a in authors[:4]:
        total = conn.execute(
            "SELECT COUNT(*) FROM encounters WHERE author=?", (a,)
        ).fetchone()[0]
        rows = conn.execute(
            "SELECT text, first_seen, replied FROM encounters "
            "WHERE author=? ORDER BY first_seen DESC LIMIT ?",
            (a, per_author),
        ).fetchall()
        if not rows:
            blocks.append(f"@{a}：没见过，第一次。")
            continue
        lines = [f"@{a}：以前见过 {total} 次——"]
        for text, ts, replied in rows:
            mark = "你回过他" if replied else "你没回"
            lines.append(f"  · 「{' '.join(text.split())[:max_chars]}」"
                         f"（{ts[:10]}，{mark}）")
        blocks.append("\n".join(lines))
    return "\n".join(blocks)


def lingering(conn: sqlite3.Connection, k: int = 3) -> str:
    """把最近惦记的几条带进上下文。空字符串表示没有——那也是一种状态。"""
    rows = conn.execute(
        "SELECT snippet, note, day, author FROM memories ORDER BY id DESC LIMIT ?", (k,)
    ).fetchall()
    if not rows:
        return ""
    lines = []
    for snippet, note, day, author in reversed(rows):
        tag = f"，{note}" if note else ""
        lines.append(f"  · 「{' '.join(snippet.split())[:50]}」— @{author}，{day}{tag}")
    return "你还惦记着：\n" + "\n".join(lines) + "\n"


REFLECT_SYS = """你在回想今天。

不要总结自己做了什么，也不要评价好坏。只想一件事：哪几条还惦记着。
「惦记」不等于「重要」——是还在脑子里转的那几句。可能一条都没有。

输出 JSON 对象。"""

REFLECT_USER = """今天看到这些：

{listing}

哪几条还惦记着？挑 0 到 3 条。没有就空着。

输出 JSON：
{{"remember": [{{"i": 编号, "note": "一个短标记，不超过 10 字，不是复述原文"}}]}}"""


def reflect(llm, conn: sqlite3.Connection, day: str | None = None) -> int:
    """一天结束时的反刍。

    跟 summarize 的区别：summarize 是把行为日志压成摘要（"我做了 N 件事"），
    reflect 是让它从**看到的东西**里挑几件还惦记的——只做选择，不做概括。
    每条都指回 encounters 的 uri，所以永远能追到原文。
    """
    if getattr(llm, "is_mock", False):
        return 0
    day = day or datetime.now().strftime("%Y-%m-%d")
    rows = conn.execute(
        "SELECT uri, author, text FROM encounters WHERE first_seen LIKE ? ORDER BY first_seen",
        (day + "%",),
    ).fetchall()
    if len(rows) < 3:
        return 0
    listing = "\n".join(
        f"{i}. @{a}: {' '.join(t.split())[:100]}"
        for i, (u, a, t) in enumerate(rows, 1)
    )
    out = llm.chat(REFLECT_SYS, REFLECT_USER.format(listing=listing),
                   temperature=0.6, max_tokens=800)
    try:
        items = json.loads(out).get("remember") or []
    except json.JSONDecodeError:
        return 0
    n = 0
    for it in items[:3]:
        try:
            i = int(it.get("i", 0))
        except (TypeError, ValueError):
            continue
        if not (1 <= i <= len(rows)):
            continue
        uri, author, text = rows[i - 1]
        conn.execute(
            "INSERT INTO memories(day,uri,author,snippet,note,ts) VALUES(?,?,?,?,?,?)",
            (day, uri, author, " ".join(text.split())[:200],
             str(it.get("note", ""))[:40], now_iso()),
        )
        n += 1
    conn.commit()
    return n


def parse_decision(raw: str) -> dict:
    s = raw.strip()
    if s.startswith("```"):
        parts = s.split("```")
        s = (parts[1] if len(parts) > 1 else s[3:]).lstrip("json").strip()
    try:
        d = json.loads(s)
    except json.JSONDecodeError:
        return {"action": "silent", "target": None, "text": "",
                "reason": f"解析失败: {raw[:80]}"}
    action = str(d.get("action", "silent")).lower()
    if action not in ("reply", "post", "silent"):
        action = "silent"
    text = str(d.get("text") or "").strip()
    if action != "silent" and not text:
        action = "silent"
    if len(text) > 280:
        text = text[:277] + "..."
    tgt = d.get("target")
    try:
        tgt = int(tgt) if tgt is not None else None
    except (TypeError, ValueError):
        tgt = None
    return {"action": action, "target": tgt, "text": text,
            "reason": str(d.get("reason") or "")[:200]}


# ---------------------------------------------------------------- 主循环

def run_round(llm, plat, conn: sqlite3.Connection, rnd: int, *,
              live: bool, persona: str, query: str, name: str, limit: int,
              clock: str = "") -> dict:
    seen = {r[0] for r in conn.execute("SELECT uri FROM seen")}
    try:
        cands = plat.read(query, limit=limit, exclude=seen)
    except RuntimeError as e:
        return {"action": "silent", "target": None, "text": "",
                "reason": f"读取失败: {e}", "seen_n": 0, "published": False,
                "tin": 0, "tout": 0}
    seen_n = len(cands)
    ts = now_iso()

    # 顺序不能反：先问「这几个人我以前见过吗」，再把他们记下来
    hist = author_history(conn, cands)
    for c in cands:
        conn.execute(
            "INSERT OR IGNORE INTO encounters(uri,author,text,first_seen) VALUES(?,?,?,?)",
            (c["uri"], c.get("author", "?"), " ".join(c["text"].split())[:500], ts),
        )

    # 发言预算：把「说话」变成稀缺资源。dry-run 也算数，否则测不出真实节奏。
    today = datetime.now().strftime("%Y-%m-%d")
    said = conn.execute(
        "SELECT COUNT(*) FROM events WHERE action IN ('reply','post') AND ts LIKE ?",
        (today + "%",),
    ).fetchone()[0]
    budget = int(os.environ.get("DAILY_BUDGET", "3"))
    left = max(0, budget - said)
    capped = False

    if left <= 0:
        capped = True
        rec = {"action": "silent", "target": None, "text": "",
               "reason": f"今天已经开口 {said} 次，用完了，不说了"}
        tin = tout = 0
    elif not cands:
        rec = {"action": "silent", "target": None, "text": "", "reason": "没有新东西可看"}
        tin = tout = 0
    else:
        mode = getattr(plat, "mode", "feed")
        system = SYSTEM_TMPL.format(
            name=name, persona=persona, clock=clock or "不知道几点",
            scene=SCENE.get(mode, SCENE["feed"]),
            progress=PROGRESS.get(mode, PROGRESS["feed"]).format(said=said, left=left),
            rules=RULES.get(mode, RULES["feed"]))
        if mode == "chat":
            user = USER_CHAT.format(
                posts=render_posts(cands, mode), recent=recent_lines(conn),
                histories=hist, lingering=lingering(conn))
        else:
            user = USER_TMPL.format(n=len(cands), posts=render_posts(cands, mode),
                                    recent=recent_lines(conn), histories=hist,
                                    lingering=lingering(conn))
        raw = llm.chat(system, user)
        rec = parse_decision(raw)
        tin, tout = llm.tin, llm.tout
        llm.tin = llm.tout = 0

    target = None
    if rec["action"] == "reply" and cands:
        if getattr(plat, "mode", "feed") == "chat":
            target = cands[0]      # 私聊里只有对方这一条，不需要编号
        elif rec["target"] and 1 <= rec["target"] <= len(cands):
            target = cands[rec["target"] - 1]

    published = False
    allow_write = live or plat.name == "local"
    if allow_write and rec["action"] != "silent" and plat.name != "null":
        try:
            if getattr(plat, "mode", "feed") == "chat":
                # 秒回本身就是破绽。真人看到消息、放下手里的事、打字，总归要几秒。
                lo, hi = (float(x) for x in
                          os.environ.get("CHAT_DELAY", "1.5,5").split(","))
                time.sleep(random.uniform(lo, hi))
            res = plat.write(rec["text"], target)
            if isinstance(res, dict):
                detail = res.get("detail", "")
                rec["write_detail"] = detail
                # 部分失败也算失败 —— 之前只看 ok，发丢第二条没人知道
                if res.get("ok") is False:
                    rec["reason"] += f" | {detail}"
                    print(f"      [写入异常] {detail}")
            else:
                published = True
        except RuntimeError as e:
            rec["reason"] += f" | 发布失败: {e}"

    if target:
        conn.execute("UPDATE encounters SET replied=1 WHERE uri=?", (target["uri"],))
    conn.execute(
        "INSERT INTO events(ts,round,kind,action,target,author,seen_n,out_text,reason,"
        "tin,tout,live,platform) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (ts, rnd, "skipped" if capped else ("published" if published else "decision"), rec["action"],
         target["uri"] if target else None, target["author"] if target else None,
         seen_n, rec["text"], rec["reason"], tin, tout, int(live), plat.name),
    )
    for c in cands:
        conn.execute("INSERT OR IGNORE INTO seen(uri,ts) VALUES(?,?)", (c["uri"], ts))
    conn.commit()

    RUNS_DIR.mkdir(exist_ok=True)
    with (RUNS_DIR / f"{datetime.now():%Y%m%d}.jsonl").open("a", encoding="utf-8") as f:
        f.write(json.dumps({"ts": ts, "round": rnd, "platform": plat.name, "seen_n": seen_n,
                            "candidates": cands, **rec, "live": live,
                            "tin": tin, "tout": tout}, ensure_ascii=False) + "\n")
    return {**rec, "seen_n": seen_n, "published": published, "tin": tin, "tout": tout}


def summarize(llm, conn: sqlite3.Connection) -> None:
    if getattr(llm, "is_mock", False):
        return
    rows = conn.execute(
        "SELECT ts,action,reason,out_text FROM events WHERE kind IN ('decision','published')"
        " ORDER BY id DESC LIMIT 30"
    ).fetchall()
    if len(rows) < 5:
        return
    txt = "\n".join(f"{r[0][:16]} [{r[1]}] {r[2]} :: {r[3][:60]}" for r in rows)
    out = llm.chat("你是一个观察者。把这段 agent 的行为日志压缩成 3 行事实，不要评价。输出 JSON。",
                   f'日志：\n{txt}\n\n输出 {{"summary": "..."}}',
                   temperature=0.3, max_tokens=400)
    try:
        s = json.loads(out).get("summary", "")
    except json.JSONDecodeError:
        s = out[:400]
    if s:
        conn.execute("INSERT INTO episodes(ts,summary) VALUES(?,?)", (now_iso(), s))
        conn.commit()
        print(f"[episode] {s}")


def report(conn: sqlite3.Connection) -> None:
    total = conn.execute("SELECT COUNT(*) FROM events").fetchone()[0]
    if not total:
        print("还没有数据。先跑几轮。")
        return
    by = conn.execute("SELECT action, COUNT(*) FROM events GROUP BY action ORDER BY 2 DESC").fetchall()
    tin = conn.execute("SELECT COALESCE(SUM(tin),0) FROM events").fetchone()[0]
    tout = conn.execute("SELECT COALESCE(SUM(tout),0) FROM events").fetchone()[0]
    pub = conn.execute("SELECT COUNT(*) FROM events WHERE kind='published'").fetchone()[0]
    plats = conn.execute("SELECT platform, COUNT(*) FROM events GROUP BY platform").fetchall()
    print(f"\n轮次 {total}    实际写入 {pub}    平台 " +
          "  ".join(f"{p}={c}" for p, c in plats))
    silent = dict(by).get("silent", 0)
    print("动作分布：" + "  ".join(f"{a}={c}({c/total:.0%})" for a, c in by))
    flag = "   <- 低于 80%，话太多" if silent / total < 0.8 else "   <- ok"
    print(f"沉默占比 {silent/total:.0%}{flag}")
    if tin or tout:
        print(f"tokens  输入 {tin:,}  输出 {tout:,}")
    print("\n最近 12 条决策：")
    for ts, a, r, t in conn.execute(
        "SELECT ts,action,reason,out_text FROM events ORDER BY id DESC LIMIT 12"
    ):
        print(f"  {ts[:16]}  [{a}]  {r[:58]}")
        if t:
            print(f"              「{t[:70]}」")


def selftest() -> None:
    d = parse_decision('{"action":"reply","target":"2","text":"嗯，这个我也想过。","reason":"接得上"}')
    assert d["action"] == "reply" and d["target"] == 2, d
    d = parse_decision('```json\n{"action":"silent","target":null,"text":"","reason":"没话说"}\n```')
    assert d["action"] == "silent", d
    assert parse_decision("完全不是 JSON")["action"] == "silent"
    d = parse_decision('{"action":"post","text":"' + "长" * 400 + '","reason":"x"}')
    assert len(d["text"]) == 280, len(d["text"])
    feed = ROOT / "feed" / "sample.json"
    n = len(json.loads(feed.read_text(encoding="utf-8"))) if feed.exists() else 0
    print(f"selftest ok  ·  人设 {len(load_persona())} 字  ·  假帖 {n} 条")


def _probe_llm(base: str, key: str) -> str:
    try:
        r = platforms._http("GET", f"{base.rstrip('/')}/models",
                            headers={"Authorization": f"Bearer {key}"}, timeout=20)
        ids = [m.get("id", "") for m in r.get("data", []) if m.get("id")]
        head = ", ".join(ids[:3]) + ("…" if len(ids) > 3 else "")
        return f"ok，{len(ids)} 个模型（{head}）"
    except Exception as e:
        return f"失败：{str(e)[:80]}"


def _probe_mastodon(inst: str, tok: str) -> str:
    try:
        r = platforms._http("GET", f"{inst.rstrip('/')}/api/v1/accounts/verify_credentials",
                            headers={"Authorization": f"Bearer {tok}"}, timeout=20)
        return f"ok，@{r.get('acct', '?')}（{r.get('statuses_count', '?')} 条嘟文）"
    except Exception as e:
        return f"失败：{str(e)[:80]}"


def selfcheck(keys: dict) -> None:
    """照 Codex Key Switcher 的 selfcheck：全打码，谁都不暴露明文。"""
    print("========== persona-mve 自检 ==========")
    persona = load_persona()
    print(f"人设        : {os.environ.get('PERSONA_NAME', '阿默')}（{len(persona)} 字）")
    print(f"平台        : {cfg_get(keys, 'platforms.active') or os.environ.get('PLATFORM', 'local')}")

    pk = cfg_get(keys, "llm.primary.api_key") or os.environ.get("DEEPSEEK_API_KEY", "")
    pb = cfg_get(keys, "llm.primary.base_url") or os.environ.get(
        "DEEPSEEK_BASE_URL", "https://api.deepseek.com/v1")
    print(f"LLM 主通道  : {pb}  {_mask(pk)}")
    fk = cfg_get(keys, "llm.fallback.api_key") or os.environ.get("FALLBACK_API_KEY", "")
    fb = cfg_get(keys, "llm.fallback.base_url") or os.environ.get("FALLBACK_BASE_URL", "")
    print(f"LLM 备通道  : {fb or '(未配置)'}  {_mask(fk)}")

    mi = os.environ.get("MASTODON_INSTANCE", "")
    mt = os.environ.get("MASTODON_TOKEN", "")
    print(f"Mastodon    : {mi or '(未配置)'}  token={_mask(mt)}")
    bh = os.environ.get("BLUESKY_HANDLE", "")
    bp = os.environ.get("BLUESKY_APP_PASSWORD", "")
    print(f"Bluesky     : {bh or '(未配置)'}  app-pw={_mask(bp)}")

    print("---- 连通性 ----")
    if pk:
        print(f"  主通道  : {_probe_llm(pb, pk)}")
    if fk and fb:
        print(f"  备通道  : {_probe_llm(fb, fk)}")
    if mi and mt:
        print(f"  Mastodon: {_probe_mastodon(mi, mt)}")
    if not any((pk, fk)):
        print("  （还没有任何 key，只能跑 --mock-llm）")
    print("======================================")


def probe_all() -> None:
    """一件件测可达性。换网络 / 换代理之后先跑这个，再谈选平台。"""
    import urllib.error as _ue
    import urllib.request as _ur
    from concurrent.futures import ThreadPoolExecutor

    def pad(s: str, width: int) -> str:
        w = sum(2 if ord(c) > 127 else 1 for c in s)
        return s + " " * max(0, width - w)

    targets = [
        ("DeepSeek 直连", "https://api.deepseek.com/v1/models"),
        ("本地代理 8787", "http://127.0.0.1:8787/v1/models"),
        ("Bluesky", "https://bsky.social/xrpc/_health"),
        ("Mastodon", (os.environ.get("MASTODON_INSTANCE") or "https://o3o.ca").rstrip("/")
                     + "/api/v1/instance"),
        ("豆瓣", "https://www.douban.com"),
        ("微博 API", "https://api.weibo.com"),
        ("V2EX", "https://www.v2ex.com"),
    ]

    def one(item):
        name, url = item
        out = []
        for proxyless in (True, False):
            if not proxyless and not p:
                out.append("(无代理)")
                continue
            if proxyless:
                op = _ur.build_opener(_ur.ProxyHandler({}))
            else:
                op = _ur.build_opener(_ur.ProxyHandler({"http": p, "https": p}))
            t = time.time()
            try:
                r = op.open(url, timeout=8)
                out.append(f"可达 {r.status}  {time.time()-t:.1f}s")
            except _ue.HTTPError as e:
                out.append(f"可达 {e.code}  {time.time()-t:.1f}s")
            except Exception as e:
                s = str(e)
                tag = ("代理拦截" if ("Tunnel" in s or "502" in s)
                       else "超时" if ("timed out" in s or "Timeout" in s)
                       else s[:16])
                out.append(f"{tag}  {time.time()-t:.1f}s")
        return name, out

    p = platforms.proxy_url()
    print(f"显式代理：{p or '（未配置，全部直连）'}")
    print(pad("目标", 16) + pad("直连", 20) + "经代理")
    print("-" * 58)
    with ThreadPoolExecutor(14) as ex:
        for name, outs in ex.map(one, targets):
            print(pad(name, 16) + pad(outs[0], 22) + outs[1])


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--rounds", type=int, default=1)
    ap.add_argument("--daemon", action="store_true",
                    help="常驻模式：一直跑，直到 Ctrl+C")
    ap.add_argument("--interval", type=float, default=0,
                    help="轮间隔秒数；缺省按 18-40 分钟随机")
    ap.add_argument("--live", action="store_true", help="对真平台真的发；默认 dry-run")
    ap.add_argument("--platform", default="", help="local | bluesky | null")
    ap.add_argument("--mock-llm", action="store_true", help="不接真模型，只验证管道")
    ap.add_argument("--query", default="")
    ap.add_argument("--name", default="")
    ap.add_argument("--limit", type=int, default=3, help="每轮看几条")
    ap.add_argument("--report", action="store_true")
    ap.add_argument("--selftest", action="store_true")
    ap.add_argument("--selfcheck", action="store_true", help="打码显示凭据与连通性")
    ap.add_argument("--probe", action="store_true", help="测各平台网络可达性")
    ap.add_argument("--reset", action="store_true", help="清空本地库重新开始")
    a = ap.parse_args()

    if a.selftest:
        selftest()
        return

    load_env()
    keys = load_keys()
    export_platform_keys(keys)

    if a.selfcheck:
        selfcheck(keys)
        return

    if a.probe:
        probe_all()
        return

    if a.reset and DB_PATH.exists():
        DB_PATH.unlink()
        print("[reset] 已清空 state.db")

    conn = db()
    if a.report:
        report(conn)
        return

    rounds = 0 if a.daemon else (1 if a.once else a.rounds)
    persona = load_persona()
    plat_name = (a.platform or cfg_get(keys, "platforms.active")
                 or os.environ.get("PLATFORM", "local"))
    plat = platforms.build(plat_name, ROOT)

    llm = MockLLM() if a.mock_llm else LLM(keys)
    query = a.query or os.environ.get("WATCH_QUERY", "读书")
    name = a.name or os.environ.get("PERSONA_NAME", "阿默")

    mode = "LIVE" if a.live else "DRY-RUN"
    rounds_txt = "常驻" if rounds == 0 else str(rounds)
    print(f"[start] {mode}  平台={plat.name}  模型={llm.model}  轮数={rounds_txt}")
    print(f"[persona] {len(persona)} 字   每轮看 {a.limit} 条")
    if a.mock_llm:
        print("[mock] 当前是假模型，输出无意义，只用于验证管道")

    from datetime import timedelta
    sim0 = datetime.strptime(os.environ.get("SIM_START", "08:00"), "%H:%M")
    step = int(os.environ.get("SIM_STEP_MIN", "30"))
    i = 0
    while rounds == 0 or i < rounds:
        i += 1
        if getattr(plat, "mode", "feed") == "chat":
            # 聊天用真实时间。用模拟时钟会让它以为上午九点，而实际是下午。
            clock = datetime.now().strftime("%H:%M")
        else:
            clock = (sim0 + timedelta(minutes=step * (i - 1))).strftime("%H:%M")
        r = run_round(llm, plat, conn, i, live=a.live, persona=persona,
                      query=query, name=name, limit=a.limit, clock=clock)
        tag = {"silent": "…", "reply": "→ 回", "post": "＋ 发"}[r["action"]]
        print(f"[{i:>2}] {clock}  看到 {r['seen_n']:>2} 条  {tag}  {r['reason'][:50]}")
        if r["text"]:
            print(f"      「{r['text'][:100]}」")
        if r["published"]:
            print(f"      [已写入] {r.get('write_detail', '')}")
        if rounds == 0 or i < rounds:
            chat_mode = getattr(plat, "mode", "feed") == "chat"
            wait = a.interval or (0 if chat_mode else random.uniform(1080, 2400))
            if wait > 0:
                print(f"      睡 {wait/60:.0f} 分钟")
                time.sleep(wait)

    n = reflect(llm, conn)
    if n:
        print(f"\n[反刍] 惦记着 {n} 条，已写进记忆")
    if not getattr(llm, "is_mock", False):
        print(f"\n模型 {llm.model}  本轮消耗 输入 {llm.tin:,} / 输出 {llm.tout:,} tokens")
    report(conn)


if __name__ == "__main__":
    main()
