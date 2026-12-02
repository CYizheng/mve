#!/usr/bin/env python3
"""
平台适配层。

主循环只认两个动作：read() 拿候选帖，write() 发一条。
换平台 = 加一个类，不动 mve.py 一行。

统一约定：Post 是 dict，至少含
    uri / cid / author / text / at
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


_DIRECT = ("127.0.0.1", "localhost", "api.deepseek.com",
           "qq.com", "sgroup.qq.com")


def proxy_url() -> str:
    """显式代理，来自 keys.json 的 network.proxy。

    刻意不读 http_proxy 环境变量：这台机器上它被别的东西设成了
    127.0.0.1:60948（不通外网），而 Clash 的真实端口是 7890 且只写在注册表里，
    Python 读不到。所以代理必须显式指定，宁可直连也不要走错端口。
    """
    return os.environ.get("NETWORK_PROXY", "").strip()


def _opener_for(url: str):
    """国内直连域名绕过代理，其余走显式配置的代理。"""
    host = urllib.parse.urlparse(url).hostname or ""
    if any(host == d or host.endswith("." + d) for d in _DIRECT):
        return urllib.request.build_opener(urllib.request.ProxyHandler({}))
    p = proxy_url()
    if p:
        return urllib.request.build_opener(
            urllib.request.ProxyHandler({"http": p, "https": p}))
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _http(method: str, url: str, *, headers=None, body=None, timeout=60):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Content-Type", "application/json")
    req.add_header("Accept", "application/json")
    # 默认 UA "Python-urllib/3.x" 会被 Mastodon 实例的 Cloudflare 直接 403
    req.add_header("User-Agent",
                   os.environ.get("HTTP_UA", "persona-mve/0.1 (personal bot experiment)"))
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    try:
        with _opener_for(url).open(req, timeout=timeout) as r:
            raw = r.read().decode("utf-8", errors="replace")
            return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", errors="replace")[:600]
        raise RuntimeError(f"{method} {url} -> HTTP {e.code}: {detail}") from None


# ---------------------------------------------------------------- 本地喂料

class LocalFeed:
    """从 feed/*.json 读假时间线。没有账号时用它把人格逻辑跑通。"""

    name = "local"
    mode = "feed"

    def __init__(self, feed_dir: Path, out_path: Path, batch: int = 3):
        self.batch = batch
        self.out_path = out_path
        want = os.environ.get("FEED_FILE", "").strip()
        files = sorted(Path(feed_dir).glob("*.json"))
        if want:
            files = [f for f in files if f.name == want]
        self.posts: list[dict] = []
        for f in files:
            data = json.loads(f.read_text(encoding="utf-8"))
            if isinstance(data, list):
                self.posts.extend(data)
        print(f"[local] {want or '全部'} → {len(self.posts)} 条，每轮吐 {batch} 条")

    def read(self, query: str, limit: int, exclude: set[str] | None = None) -> list[dict]:
        exclude = exclude or set()
        fresh = [p for p in self.posts if p.get("uri") not in exclude]
        return fresh[:max(1, limit)]

    def write(self, text: str, reply_to: dict | None = None) -> dict:
        rec = {
            "ts": _now(),
            "text": text,
            "reply_to": (reply_to or {}).get("uri"),
            "reply_author": (reply_to or {}).get("author"),
        }
        self.out_path.parent.mkdir(exist_ok=True)
        with self.out_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        return rec


class NullPlatform:
    """空转：永远读不到东西，用来单独测 LLM 链路。"""

    name = "null"
    mode = "feed"

    def read(self, query: str, limit: int, exclude: set[str] | None = None) -> list[dict]:
        return []

    def write(self, text: str, reply_to: dict | None = None) -> dict:
        return {"ts": _now(), "text": text, "reply_to": None}


# ---------------------------------------------------------------- Bluesky

class Bluesky:
    name = "bluesky"
    mode = "feed"

    def __init__(self) -> None:
        pds = os.environ.get("BLUESKY_PDS", "https://bsky.social").rstrip("/")
        self.pds = f"{pds}/xrpc"
        handle = os.environ.get("BLUESKY_HANDLE", "").strip()
        pw = os.environ.get("BLUESKY_APP_PASSWORD", "").strip()
        if not handle or not pw:
            raise SystemExit("选了 bluesky 但缺 BLUESKY_HANDLE / BLUESKY_APP_PASSWORD")
        s = _http(
            "POST",
            f"{self.pds}/com.atproto.server.createSession",
            body={"identifier": handle, "password": pw},
        )
        self.did = s["did"]
        self.handle = s.get("handle", handle)
        self.jwt = s["accessJwt"]

    def _h(self):
        return {"Authorization": f"Bearer {self.jwt}"}

    def read(self, query: str, limit: int, exclude: set[str] | None = None) -> list[dict]:
        exclude = exclude or set()
        qs = urllib.parse.urlencode({"q": query, "limit": min(limit * 3, 25), "sort": "latest"})
        r = _http("GET", f"{self.pds}/app.bsky.feed.searchPosts?{qs}", headers=self._h())
        out = []
        for p in r.get("posts", []):
            uri = p.get("uri")
            if not uri or uri in exclude:
                continue
            rec = p.get("record") or {}
            if rec.get("reply"):          # 冒烟阶段不碰 thread
                continue
            out.append({
                "uri": uri,
                "cid": p.get("cid"),
                "author": (p.get("author") or {}).get("handle", "?"),
                "text": rec.get("text", ""),
                "at": rec.get("createdAt", ""),
            })
            if len(out) >= limit:
                break
        return out

    def write(self, text: str, reply_to: dict | None = None) -> dict:
        rec = {"$type": "app.bsky.feed.post", "text": text, "createdAt": _now()}
        if reply_to:
            ref = {"uri": reply_to["uri"], "cid": reply_to["cid"]}
            rec["reply"] = {"root": ref, "parent": ref}
        return _http(
            "POST",
            f"{self.pds}/com.atproto.repo.createRecord",
            headers=self._h(),
            body={"repo": self.did, "collection": "app.bsky.feed.post", "record": rec},
        )


class Mastodon:
    """Mastodon / 长毛象。中文实例是唯一「中文社区 + 完全开放 API」的组合。

    凭据：实例地址 + 个人 access token
      Preferences → Development → New application
      勾 read:statuses + write:statuses，复制 Your access token
    """

    name = "mastodon"
    mode = "feed"

    def __init__(self) -> None:
        inst = os.environ.get("MASTODON_INSTANCE", "").strip().rstrip("/")
        tok = os.environ.get("MASTODON_TOKEN", "").strip()
        if not inst or not tok:
            raise SystemExit("选了 mastodon 但缺 MASTODON_INSTANCE / MASTODON_TOKEN")
        self.base = inst
        self.token = tok
        self.tag = os.environ.get("MASTODON_TAG", "").strip()

    def _h(self):
        return {"Authorization": f"Bearer {self.token}"}

    @staticmethod
    def _strip(html: str) -> str:
        """content 是 HTML，剥成纯文本。"""
        import re as _re
        s = _re.sub(r"<br\s*/?>", "\n", html or "")
        s = _re.sub(r"</p>", "\n", s)
        s = _re.sub(r"<[^>]+>", "", s)
        for a, b in (("&amp;", "&"), ("&lt;", "<"), ("&gt;", ">"),
                     ("&quot;", '"'), ("&#39;", "'"), ("&apos;", "'")):
            s = s.replace(a, b)
        return _re.sub(r"\n{2,}", "\n", s).strip()

    def read(self, query: str, limit: int, exclude: set[str] | None = None) -> list[dict]:
        exclude = exclude or set()
        tag = self.tag or query
        if tag:
            path = f"/api/v1/timelines/tag/{urllib.parse.quote(tag)}"
        else:
            path = "/api/v1/timelines/public?local=true"
        qs = urllib.parse.urlencode({"limit": min(limit * 3, 40)})
        sep = "&" if "?" in path else "?"
        r = _http("GET", f"{self.base}{path}{sep}{qs}", headers=self._h())
        out = []
        for s in r if isinstance(r, list) else []:
            uri = s.get("uri") or s.get("url")
            if not uri or uri in exclude:
                continue
            if s.get("reblog"):           # 转嘟跳过
                continue
            acct = (s.get("account") or {}).get("acct", "?")
            out.append({
                "uri": uri,
                "id": s.get("id"),        # Mastodon 用数字 id 回复，不是 uri
                "author": acct,
                "text": self._strip(s.get("content", "")),
                "at": s.get("created_at", ""),
            })
            if len(out) >= limit:
                break
        return out

    def write(self, text: str, reply_to: dict | None = None) -> dict:
        body = {"status": text, "visibility": "public"}
        if reply_to and reply_to.get("id"):
            body["in_reply_to_id"] = reply_to["id"]
        return _http("POST", f"{self.base}/api/v1/statuses", headers=self._h(), body=body)


class QQBot:
    """QQ 官方机器人（个人版）。

    推送模型，不是拉取：WebSocket 后台收消息进队列，read() 从队列取，write() 走 HTTP 回。
    2026-11 文档的限制：单聊被动回复 60 分钟内最多 4 次；主动消息每用户每月 4 条。
    """

    name = "qqbot"
    mode = "chat"
    API = "https://api.sgroup.qq.com"

    def __init__(self) -> None:
        import queue
        import sys

        libs = Path(__file__).resolve().parent / "tools" / "pylibs"
        if libs.exists() and str(libs) not in sys.path:
            sys.path.insert(0, str(libs))

        self.appid = os.environ.get("QQBOT_APPID", "").strip()
        self.secret = os.environ.get("QQBOT_SECRET", "").strip()
        if not self.appid or not self.secret:
            raise SystemExit("缺 QQBOT_APPID / QQBOT_SECRET，填进 keys.json 的 platforms.qqbot")
        self.token = ""
        self.expires = 0.0
        self.q: queue.Queue = queue.Queue()
        self._refresh()
        self._spawn()

    # -- 认证 ------------------------------------------------------
    def _refresh(self) -> None:
        r = _http("POST", "https://bots.qq.com/app/getAppAccessToken",
                  body={"appId": self.appid, "clientSecret": self.secret})
        self.token = r["access_token"]
        self.expires = time.time() + int(r.get("expires_in", 7200)) - 180

    def _h(self) -> dict:
        if time.time() > self.expires:
            self._refresh()
        return {"Authorization": f"QQBot {self.token}"}

    # -- 长连接 ----------------------------------------------------
    def _spawn(self) -> None:
        import threading
        threading.Thread(target=self._run_forever, daemon=True).start()

    def _run_forever(self) -> None:
        import websocket
        while True:
            try:
                gw = _http("GET", f"{self.API}/gateway", headers=self._h())
                ws = websocket.WebSocketApp(
                    gw["url"],
                    on_message=self._on_msg,
                    on_open=lambda w: print("[qqbot] ws 已连接", flush=True),
                    on_error=lambda w, e: print(f"[qqbot] ws 错误：{str(e)[:80]}", flush=True),
                    on_close=lambda w, c, m: print(f"[qqbot] ws 断开 code={c}", flush=True))
                print("[qqbot] 开始长连接", flush=True)
                ws.run_forever(ping_interval=30)
            except Exception as e:
                print(f"[qqbot] 连接中断：{str(e)[:60]}，5 秒后重连")
            time.sleep(5)

    def _on_msg(self, ws, raw) -> None:
        import threading

        d = json.loads(raw)
        op = d.get("op")
        if op not in (11, 12):
            print(f"[qqbot] ← op={op} t={d.get('t') or '-'}", flush=True)
        if op == 10:                       # hello → 发心跳 + identify
            iv = int((d.get("d") or {}).get("heartbeat_interval", 30000)) / 1000

            def beat():
                while True:
                    time.sleep(iv)
                    try:
                        ws.send(json.dumps({"op": 1, "d": None}))
                    except Exception:
                        return

            threading.Thread(target=beat, daemon=True).start()
            ws.send(json.dumps({
                "op": 2,
                "d": {"token": f"QQBot {self.token}",
                      "intents": 1 << 25,          # 群与单聊消息事件
                      "properties": {"$os": "windows", "$browser": "mve", "$device": "pc"}},
            }))
        elif op == 0:
            t = d.get("t") or ""
            if t in ("C2C_MESSAGE_CREATE", "GROUP_AT_MESSAGE_CREATE"):
                self._push(t, d.get("d") or {})
        elif op in (7, 9):
            print(f"[qqbot] op={op}，需要重连")

    def _push(self, t: str, d: dict) -> None:
        author = d.get("author") or {}
        openid = author.get("user_openid") or author.get("member_openid") or ""
        self.q.put({
            "uri": d.get("id") or f"qq://{time.time()}",
            "id": d.get("id", ""),
            "msg_id": d.get("id", ""),
            "openid": openid,
            "group": d.get("group_openid", ""),
            "type": t,
            "author": f"qq:{openid[:8]}" if openid else "qq:?",
            "text": (d.get("content") or "").strip(),
            "at": "",
        })

    # -- 接口 ------------------------------------------------------
    def read(self, query: str, limit: int, exclude: set[str] | None = None) -> list[dict]:
        exclude = exclude or set()
        out: list[dict] = []
        # 推送模型：这里是在「等」消息，不是在「查」。QQ_WAIT 控制最多等多久
        deadline = time.time() + float(os.environ.get("QQ_WAIT", "120"))
        while len(out) < limit and time.time() < deadline:
            try:
                m = self.q.get(timeout=1)
            except Exception:
                continue
            if m["uri"] in exclude or not m["text"]:
                continue
            out.append(m)
        return out

    def write(self, text: str, reply_to: dict | None = None) -> dict:
        if not reply_to or not reply_to.get("msg_id"):
            return {"ok": False, "detail": "QQ 只能被动回复，缺 msg_id"}
        if reply_to.get("type") == "GROUP_AT_MESSAGE_CREATE":
            path = f"/v2/groups/{reply_to['group']}/messages"
        else:
            path = f"/v2/users/{reply_to['openid']}/messages"
        # 拆成多条发 —— 他连发段中位就是 2 条，挤成一条会显得很"整"
        parts = [p.strip() for p in text.replace("\\n", "\n").split("\n") if p.strip()]
        if not parts:
            return {"ok": False, "detail": "空消息"}
        # QQ 被动回复上限 4 条；超出的合并到最后一条，不静默丢弃
        if len(parts) > 4:
            parts = parts[:3] + [" ".join(parts[3:])]

        sent, errs = 0, []
        for i, p in enumerate(parts, 1):
            try:
                _http("POST", f"{self.API}{path}", headers=self._h(),
                      body={"content": p, "msg_type": 0,
                            "msg_id": reply_to["msg_id"],
                            # msg_seq 必填：同一个 msg_id 连发时不带序号，
                            # 第二条起会被拒 HTTP 400 / 40054005「消息被去重」
                            "msg_seq": i})
                sent += 1
                if i < len(parts):
                    time.sleep(0.8)          # 两条之间喘一口气，别像机器连发
            except RuntimeError as e:
                errs.append(f"第{i}条 {str(e)[:70]}")
        return {"ok": sent == len(parts), "sent": sent, "total": len(parts),
                "detail": f"发出 {sent}/{len(parts)} 条"
                          + ("；" + "；".join(errs) if errs else "")}


class OneBot:
    """OneBot v11 协议端（NapCat / SnowCat / Lagrange.OneBot 都讲这套话）。

    和 QQ 官方 bot 的差别是本质性的：
    - 走的是**真实 QQ 号**（协议端注入官方客户端登录），所以能主动发消息、能进群、没有 20 人上限
    - 官方 bot 只有"被动回复"，这里两头都有

    连接方式是正向 WebSocket：我们作为客户端连协议端的 ws 口（默认 127.0.0.1:3001）。
    """

    name = "onebot"
    mode = "chat"

    def __init__(self) -> None:
        import queue
        import sys

        libs = Path(__file__).resolve().parent / "tools" / "pylibs"
        if libs.exists() and str(libs) not in sys.path:
            sys.path.insert(0, str(libs))

        self.url = os.environ.get("ONEBOT_WS", "ws://127.0.0.1:3001").strip()
        self.token = os.environ.get("ONEBOT_TOKEN", "").strip()
        self.self_id = 0
        self.ws = None
        self.q: queue.Queue = queue.Queue()
        self._echo: dict[str, tuple] = {}
        self._lock = __import__("threading").Lock()
        self._spawn()

    # -- 长连接 ----------------------------------------------------
    def _spawn(self) -> None:
        import threading
        threading.Thread(target=self._run_forever, daemon=True).start()

    def _run_forever(self) -> None:
        import websocket

        while True:
            url = self.url
            if self.token:
                sep = "&" if "?" in url else "?"
                url = f"{url}{sep}access_token={self.token}"
            try:
                self.ws = websocket.WebSocketApp(
                    url,
                    on_open=lambda w: print("[onebot] ws 已连接", flush=True),
                    on_message=self._on_msg,
                    on_error=lambda w, e: print(f"[onebot] ws 错误：{str(e)[:80]}", flush=True),
                    on_close=lambda w, c, m: print(f"[onebot] ws 断开 code={c}", flush=True))
                print(f"[onebot] 连接 {self.url}", flush=True)
                self.ws.run_forever(ping_interval=30)
            except Exception as e:
                print(f"[onebot] 连接中断：{str(e)[:60]}，5 秒后重连", flush=True)
            self.ws = None
            time.sleep(5)

    def _on_msg(self, ws, raw) -> None:
        try:
            d = json.loads(raw)
        except Exception:
            return

        # 动作的返回值：按 echo 交回给等待中的线程
        if "echo" in d and d.get("echo") in self._echo:
            ev, box = self._echo.pop(d["echo"])
            box.append(d)
            ev.set()
            return

        if d.get("post_type") == "meta_event":
            if d.get("meta_event_type") == "lifecycle":
                self.self_id = int(d.get("self_id") or 0)
                print(f"[onebot] 已登录 QQ {self.self_id}", flush=True)
            return

        if d.get("post_type") != "message":
            return

        uid = int(d.get("user_id") or 0)
        if uid and uid == int(d.get("self_id") or 0):
            return                                  # 自己发的不接，否则会自问自答

        mt = d.get("message_type")
        raw_msg = d.get("raw_message") or ""
        at_me = False
        if mt == "group":
            for seg in d.get("message") or []:
                if seg.get("type") == "at" and str(seg.get("data", {}).get("qq")) == str(d.get("self_id")):
                    at_me = True
            # 群里只接叫到自己的话。没叫还接，那是刷屏，不是社交。
            if not at_me:
                return
            raw_msg = re.sub(r"\[CQ:at,[^\]]*\]", "", raw_msg).strip()

        if not raw_msg.strip():
            return

        sender = d.get("sender") or {}
        who = sender.get("card") or sender.get("nickname") or str(uid)
        self.q.put({
            "uri": f"onebot://{d.get('message_id')}",
            "id": d.get("message_id"),
            "msg_id": d.get("message_id"),
            "user_id": uid,
            "group": d.get("group_id") or 0,
            "type": mt,
            "at_me": at_me,
            "author": who,
            "text": raw_msg,
            "ts": _now(),
        })
        print(f"[onebot] ← {mt} {who}: {raw_msg[:40]}", flush=True)

    # -- 调用 ------------------------------------------------------
    def _call(self, action: str, params: dict, timeout: float = 20) -> dict:
        import threading
        import uuid as _uuid

        if not self.ws:
            return {"ok": False, "detail": "协议端未连接"}
        echo = _uuid.uuid4().hex
        ev, box = threading.Event(), []
        self._echo[echo] = (ev, box)
        try:
            self.ws.send(json.dumps({"action": action, "params": params, "echo": echo},
                                    ensure_ascii=False))
            if not ev.wait(timeout):
                return {"ok": False, "detail": f"{action} 超时"}
            d = box[0]
            if d.get("status") == "ok" or d.get("retcode") == 0:
                return {"ok": True, "data": d.get("data") or {}}
            return {"ok": False, "detail": f"{action} retcode={d.get('retcode')} {d.get('message') or d.get('wording') or ''}"}
        finally:
            self._echo.pop(echo, None)

    # -- 接口 ------------------------------------------------------
    def read(self, query: str, limit: int, exclude: set[str] | None = None) -> list[dict]:
        exclude = exclude or set()
        out: list[dict] = []
        deadline = time.time() + float(os.environ.get("ONEBOT_WAIT", "120"))
        while len(out) < limit and time.time() < deadline:
            try:
                c = self.q.get(timeout=max(0.5, deadline - time.time()))
            except Exception:
                break
            if c["uri"] in exclude:
                continue
            out.append(c)
        return out

    def write(self, text: str, reply_to: dict | None = None) -> dict:
        parts = [p.strip() for p in text.replace("\\n", "\n").split("\n") if p.strip()]
        if not parts:
            return {"ok": False, "detail": "空消息"}
        if len(parts) > 4:
            parts = parts[:3] + [" ".join(parts[3:])]

        if reply_to and reply_to.get("group"):
            action = "send_group_msg"
            base = {"group_id": reply_to["group"]}
        elif reply_to:
            action = "send_private_msg"
            base = {"user_id": reply_to["user_id"]}
        else:
            return {"ok": False, "detail": "缺回复对象"}

        sent, errs = 0, []
        for i, p in enumerate(parts, 1):
            r = self._call(action, {**base, "message": p})
            if r["ok"]:
                sent += 1
                if i < len(parts):
                    time.sleep(0.8)
            else:
                errs.append(f"第{i}条 {r.get('detail', '')[:60]}")
        return {"ok": sent == len(parts), "sent": sent, "total": len(parts),
                "detail": f"发出 {sent}/{len(parts)} 条"
                          + ("；" + "；".join(errs) if errs else "")}


class Android:
    """真手机。没有时间线 API，只有当前这一屏。

    依赖 uiautomator2（装在 tools/pylibs，不进全局 site-packages）。
    write() 默认只探测不真发，ANDROID_LIVE=1 才动手。
    """

    name = "android"
    mode = "feed"

    NOISE = re.compile(
        r"^(首页|发现|发布|消息|我|关注|推荐|视频|直播|搜索|返回|更多|分享|收藏|评论|"
        r"点赞|已关注|关注你|回复|发送|取消|确定|完成|编辑|设置|通知|私信|购物|团购|"
        r"\d+|[0-9.]+万?|[0-9]+:[0-9]+|刚刚|\d+分钟前|\d+小时前|\d+天前|\d+-\d+)$"
    )

    def __init__(self) -> None:
        import sys

        libs = Path(__file__).resolve().parent / "tools" / "pylibs"
        if libs.exists() and str(libs) not in sys.path:
            sys.path.insert(0, str(libs))
        try:
            import uiautomator2 as u2
        except ImportError:
            raise SystemExit("缺 uiautomator2：pip install --target tools/pylibs "
                             "-i https://mirrors.aliyun.com/pypi/simple/ uiautomator2")
        serial = os.environ.get("ANDROID_SERIAL", "").strip()
        try:
            self.d = u2.connect(serial) if serial else u2.connect()
            self.d.info
        except Exception as e:
            raise SystemExit(f"连不上手机：{e}\n先配对：adb pair / adb connect")
        self.pkg = os.environ.get("ANDROID_PACKAGE", "").strip()
        self.live = os.environ.get("ANDROID_LIVE", "0").strip() == "1"

    # -- 内部 ------------------------------------------------------
    def _wake(self) -> None:
        if not self.d.info.get("screenOn"):
            self.d.screen_on()
            time.sleep(0.6)

    def _foreground(self) -> str:
        cur = self.d.app_current().get("package", "")
        if self.pkg and cur != self.pkg:
            self.d.app_start(self.pkg)
            time.sleep(2.5)
            cur = self.d.app_current().get("package", "")
        return cur

    def _nodes(self) -> list[dict]:
        import xml.etree.ElementTree as ET

        root = ET.fromstring(self.d.dump_hierarchy(compressed=False))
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

    @classmethod
    def _cluster(cls, nodes: list[dict], min_len: int = 8) -> list[str]:
        """把满屏文本按纵向间隔聚成「帖子」。没有结构信息，只能这样。

        做成 classmethod 是为了能在没有真机时用假节点测试。
        """
        groups: list[list[dict]] = []
        last_y = -999
        for n in nodes:
            if cls.NOISE.match(n["text"]) or len(n["text"]) < min_len:
                continue
            if n["y"] - last_y > 220 and groups:
                groups.append([])
            if not groups:
                groups.append([])
            groups[-1].append(n)
            last_y = n["y"]
        return [body for g in groups
                if len(body := " ".join(x["text"] for x in g)) >= min_len][:99]

    # -- 接口 ------------------------------------------------------
    def read(self, query: str, limit: int, exclude: set[str] | None = None) -> list[dict]:
        exclude = exclude or set()
        self._wake()
        self._foreground()
        out = []
        for body in self._cluster(self._nodes()):
            uri = "android://" + hashlib.md5(body.encode()).hexdigest()[:16]
            if uri in exclude:
                continue
            out.append({"uri": uri, "id": uri, "author": "?", "text": body[:400], "at": ""})
            if len(out) >= limit:
                break
        return out

    def write(self, text: str, reply_to: dict | None = None) -> dict:
        """返回 {ok, detail}。默认 dry-run，只报告「找不找得到该点的地方」。"""
        self._wake()
        self._foreground()
        box = self.d(className="android.widget.EditText")
        if not box.exists:
            return {"ok": False, "detail": "找不到输入框（可能没在发帖页）"}
        if not self.live:
            return {"ok": False,
                    "detail": "dry-run：找到输入框，未输入。ANDROID_LIVE=1 才真发"}
        box.click()
        time.sleep(0.4)
        self.d.send_keys(text)
        time.sleep(0.4)
        btn = self.d(textContains="发布") | self.d(textContains="发送")
        if not btn.exists:
            return {"ok": False, "detail": "输入了文字，但找不到发布/发送按钮"}
        btn.click()
        time.sleep(2.5)
        still = self.d(className="android.widget.EditText")
        if still.exists and text[:10] in (still.get_text() or ""):
            return {"ok": False, "detail": "点了发布但文字还在输入框里，判定失败"}
        return {"ok": True, "detail": "已发布"}


def build(name: str, root: Path):
    name = (name or "local").lower()
    if name == "bluesky":
        return Bluesky()
    if name == "mastodon":
        return Mastodon()
    if name == "qqbot":
        return QQBot()
    if name == "onebot":
        return OneBot()
    if name == "android":
        return Android()
    if name == "null":
        return NullPlatform()
    return LocalFeed(root / "feed", root / "runs" / "local_out.jsonl")
