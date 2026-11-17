#!/usr/bin/env python3
"""库库 30 天签到助手: 签到 → 补签 → 做任务 → 抽奖。

默认用 Playwright 真浏览器完成签到/领奖/补签/抽奖/任务上报 (KUKU_MODE=browser):
打开活动页 → 点「立即签到」→ 从 network 里捞 signin 响应; 其余写操作在活动页里
调用前端自己的请求实例, 由前端 AntiRequest 生成真实的 jt / jsToken。
Kuku 类(requests)只用来查询 (homepage、任务列表、抽奖次数, 都不挂 anti)。
KUKU_MODE=http 可退回旧的纯 HTTP 写法 (不推荐, 参数是伪造的)。

    python3 scripts/kuku.py

Cookie 取环境变量 KUKU_COOKIE, 没有则读项目根目录 cookie.txt。
"""

import base64
import json
import os
import pathlib
import random
import re
import sys
import time
import unicodedata
import urllib.parse
import uuid

import requests

ROOT = pathlib.Path(__file__).resolve().parent.parent

BASE = "https://kuku.baidu.com"
TID = "291651792210"  # 活动 tid
LOTTERY_TID = "652831792323"  # 抽奖 tid
APP_ID = 123971023
CLIENTTYPE = 400
VERSION = "1.6.32"
CHANNEL = "chunlei"
DELAY = (4.0, 9.0)
COOKIE_FILE = ROOT / "cookie.txt"
SUMMARY_FILE = ROOT / "summary.txt"
ACT_URL = f"{BASE}/operation/activitys/kukuPcSignAct/main"
MODE = (os.environ.get("KUKU_MODE") or "browser").strip().lower()
# 8002 = 账号/环境被风控 ("账号异常，无法参与活动"), 不是签到逻辑错误, 单独标记
RISK_ERRNO = {8002}
# 只有风控、没有其他致命问题时的退出码, workflow 据此打 warning 而不是让 job 变红
EXIT_RISK = 3


GENFLOW_QUERY = {
    "clienttype": CLIENTTYPE,
    "app_id": APP_ID,
    "web": 1,
    "channel": CHANNEL,
    "version": VERSION,
}

# AntiRequest 反作弊 (前端 HtjConfig.urlMap): 这三个接口需携带 jsToken/ev/jt。
# 已签到时的 already signed 不代表省略 jt 也能完成首次签到。
HTJ_AID = 15459
HTJ_EV = {
    "/act/v2/kukuai30/signin": "sign",
    "/act/v2/kukuai30/claimreward": "reward",
    "/act/v2/component/lottery/lotterycommit": "lottery",
}

# task_type -> (完成方式, 说明)
AUTO_TASKS = {
    "249": ("chat", "与库库聊聊热门话题"),
    "259": ("chat", "召唤任意专家并发起对话"),
    "251": ("knowledge", "浏览10s知识广场"),
}
# 需真人/客户端/网盘操作, 跳过
MANUAL_TASKS = {
    "250": "需好友通过邀请链接对话",
    "252": "需新用户下载登录库库PC端",
    "260": "需在客户端导入网盘文件",
    "261": "需在客户端上传本地文件",
    "263": "需下载并登录库库PC客户端",
}

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/155.0.0.0 Safari/537.36"
    ),
    "Origin": BASE,
    "Referer": f"{BASE}/operation/activitys/kukuPcSignAct/main",
    "X-Requested-With": "XMLHttpRequest",
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "zh-CN,zh;q=0.9",
}

# 运行结果汇总, 供 workflow 输出
RESULT = {
    "account": [],
    "sign": None,
    "claims": [],
    "tasks": [],
    "lottery": [],
    "errors": [],
    "fatal": None,
    "risk": False,
}


# 输出
class C:
    """ANSI 着色, 非 tty 自动关闭。"""

    on = sys.stdout.isatty()
    G = "\033[32m" if on else ""
    Y = "\033[33m" if on else ""
    R = "\033[31m" if on else ""
    D = "\033[2m" if on else ""
    B = "\033[1m" if on else ""
    X = "\033[0m" if on else ""


def width(s):
    return sum(2 if unicodedata.east_asian_width(ch) in "WF" else 1 for ch in s)


def pad(s, n):
    return s + " " * max(0, n - width(s))


def banner():
    line = "库库 30 天签到助手"
    print(f"\n{C.B}╭{'─' * (width(line) + 4)}╮{C.X}")
    print(f"{C.B}│  {line}  │{C.X}")
    print(f"{C.B}╰{'─' * (width(line) + 4)}╯{C.X}")


def section(name):
    print(f"\n{C.B}▌ {name}{C.X}")
    RESULT.setdefault("sections", []).append(name)


def ok(msg):
    print(f"  {C.G}✓{C.X} {msg}")


def skip(msg):
    print(f"  {C.D}·{C.X} {C.D}{msg}{C.X}")


def bad(msg):
    print(f"  {C.R}✗{C.X} {msg}")
    RESULT["errors"].append(str(msg))


def kv(label, value, w=10):
    print(f"  {C.D}{pad(label, w)}{C.X} {value}")


_REQ_ID = re.compile(
    r"[,，;；]?\s*['\"]?(?:request_?id|requestId|logid)['\"]?\s*[:=]\s*['\"]?[\w-]+['\"]?",
    re.I,
)


def strip_reqid(s):
    """汇总 / 推送里去掉 request_id 之类每次都变的噪音。"""
    return _REQ_ID.sub("", str(s)).strip()


def errtext(r):
    """接口错误的可读描述: 优先 errmsg, 再 show_msg; 8002 记为风控。"""
    if not isinstance(r, dict):
        return strip_reqid(r)
    no = r.get("errno", r.get("_http"))
    try:
        if int(no) in RISK_ERRNO:
            RESULT["risk"] = True
    except (TypeError, ValueError):
        pass
    msg = r.get("errmsg") or r.get("show_msg") or r.get("_err") or r.get("_text") or ""
    msg = strip_reqid(msg)
    return f"{msg} (errno {no})" if msg else f"errno {no}"


class Kuku:
    def __init__(self, cookie):
        self.s = requests.Session()
        self.s.headers.update(HEADERS)
        self.s.headers["Cookie"] = cookie
        self._js_token = None
        self._acct = None

    def account(self):
        if self._acct is None:
            r = self.s.get(
                f"{BASE}/api/genflowpro/common/userreport",
                params=dict(GENFLOW_QUERY, referrer=BASE),
                timeout=20,
            )
            d = (self._json(r).get("data")) or {}
            self._acct = {
                "bdstoken": d.get("bdstoken") or "",
                "uinfo": d.get("uinfo") or "",
                "uk": d.get("uk") or 0,
            }
        return self._acct

    def anti(self, ev):
        """AntiRequest 反作弊参数。

        关键: 服务端 /operation/activitys/api/getJsToken 现已返回 null,
        前端 window.jsToken 为 undefined 时 URL 拼接会【完全省略】jsToken 键,
        不会传空串。传 `jsToken=` 会被判定为伪造请求, 直接 errno 8001。
        """
        p = {
            "hjs": 1,
            "aid": HTJ_AID,
            "ev": ev,
            "js_env": "h5",
            "app": "universe",
            "clienttype": CLIENTTYPE,
            "jt": self.jt(),
        }
        tok = self.js_token()
        if tok:
            p["jsToken"] = tok
        return p

    def jt(self):
        """复现前端 xaf 的 jt 参数 (v30 编码)。

        注意: 不要再写 "dfxaf3 failed to load" 之类的失败痕迹,
        那会被风控识别为非真实浏览器环境。
        """
        bid = f"0x1x{random.randrange(1_000_000_000, 10_000_000_000)}"
        raw = (
            f"{bid}|{self.s.headers['Referer']}|{int(time.time() * 1000)}"
            "|h5|universe"
        )
        encoded = base64.b64encode(raw.encode("utf-8")).decode("ascii")
        chars = []
        for i, ch in enumerate(encoded):
            n = ord(ch)
            if 41 <= n <= 122:
                n += i % 32
                if n > 122:
                    n -= 82
            chars.append(chr(n))
        return "30$CODED--v30" + "".join(chars)

    def act(self, path, params=None):
        q = dict(params or {})
        if path in HTJ_EV:
            q.update(self.anti(HTJ_EV[path]))
        r = self.s.post(
            f"{BASE}{path}",
            params=q,
            json={},
            headers={"Content-Type": "application/json;charset=UTF-8"},
            timeout=20,
        )
        return self._json(r)

    def genflow(self, path, body=None, extra=None):
        q = dict(GENFLOW_QUERY)
        q.update(self.account())
        if extra:
            q.update(extra)
        r = self.s.post(
            f"{BASE}{path}",
            params=q,
            json=body or {},
            headers={"Content-Type": "application/json"},
            timeout=20,
        )
        return self._json(r)

    @staticmethod
    def _json(r):
        try:
            return r.json()
        except ValueError:
            return {"_http": r.status_code, "_text": r.text[:300]}

    def form(self, path, data):
        r = self.s.post(
            f"{BASE}{path}",
            data=data,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            timeout=20,
        )
        return self._json(r)

    def lottery_cnt(self):
        return self.form(
            "/act/v2/component/lottery/homeinfo",
            {"tid": LOTTERY_TID, "action": "lottery_cnt", "comp_ver": "2"},
        )

    def lottery_draw(self, cnt=1):
        """抽奖, GET 请求, cnt 为一次抽几个。"""
        q = {"tid": LOTTERY_TID, "cnt": cnt}
        q.update(self.anti("lottery"))
        return self._json(
            self.s.get(
                f"{BASE}/act/v2/component/lottery/lotterycommit",
                params=q,
                timeout=20,
            )
        )

    def homepage(self):
        return self.act("/act/v2/kukuai30/homepage", {"tid": TID})

    def signin(self):
        return self.act("/act/v2/kukuai30/signin", {"tid": TID})

    def claimreward(self, day):
        return self.act("/act/v2/kukuai30/claimreward", {"tid": TID, "day": day})

    def makeuptask(self, date, platform="web"):
        return self.act(
            "/act/v2/kukuai30/makeuptask",
            {"tid": TID, "date": date, "platform": platform},
        )

    def tasklist(self, task_from="kuku_signin_30_web"):
        r = self.s.get(
            f"{BASE}/api/taskscore/tasklist",
            params={"task_from": task_from},
            timeout=20,
        )
        return self._json(r)

    def js_token(self):
        if self._js_token:
            return self._js_token
        j = self._json(
            self.s.get(f"{BASE}/operation/activitys/api/getJsToken", timeout=20)
        )
        raw = urllib.parse.unquote((j.get("data") or {}).get("jsToken") or "")
        m = re.search(r'fn\(\s*"([^"]+)"\s*\)', raw)
        self._js_token = m.group(1) if m else ""
        return self._js_token

    def task_complete(self, task_from, event_type, task_id_str, session_id=None):
        body = {
            "task_from": task_from,
            "event_type": event_type,
            "task_id_str": task_id_str,
            "app_id": APP_ID,
            "clienttype": CLIENTTYPE,
            "version": VERSION,
        }
        if session_id:
            body["session_id"] = session_id
        return self.genflow(
            "/api/genflowpro/activity/taskcomplete",
            body,
            extra={"jsToken": self.js_token()},
        )

    def randomquery(self, task_from):
        return self.genflow(
            "/api/genflowpro/activity/randomquery", {"task_from": task_from}
        )

    def new_chat(self):
        """建会话并发一条真实话题消息; 返回 {session_id, client_session_id}。"""
        d = (
            self.genflow(
                "/wenchain/genflow/idallochstr",
                {"channel": "kuku_web_genflowpro_v1", "gen_type": 3},
            ).get("data")
        ) or {}
        session_id, reply_id = d.get("chat_id"), d.get("query_id")
        if not session_id:
            return None
        text = (
            (self.randomquery("kuku_signin_30_makeup").get("data") or {}).get("query")
        ) or "你好"
        client_sid = str(uuid.uuid4())
        rich = [
            {
                "id": "textId",
                "version": "1.0",
                "type": "text",
                "text": text,
                "data": {"content": text},
            }
        ]
        show_text = json.dumps(
            {
                "skills": [],
                "experts": [],
                "model_name": "auto",
                "model_display_name": "Auto",
                "think_mode": 3,
                "richInputContent": [{"type": "text", "text": text}],
                "fileInfo": [],
            },
            ensure_ascii=False,
            separators=(",", ":"),
        )
        acct = self.account()
        added = {
            "client_session_id": client_sid,
            "permission_type": 0,
            "clienttype": CLIENTTYPE,
            "app_id": APP_ID,
            "web": 1,
            "channel": CHANNEL,
            "version": VERSION,
            "bdstoken": acct["bdstoken"],
            "uinfo": acct["uinfo"],
            "uk": acct["uk"],
            "report_channel": CHANNEL,
            "report_source": "",
        }
        body = {
            "type": "message",
            "sub_type": "chat_create",
            "client_session_id": client_sid,
            "session_id": session_id,
            "reply_id": reply_id,
            "uk": "",
            "cid": 0,
            "channel": "kuku_web_genflowpro_v1",
            "device_type": CLIENTTYPE,
            "created_at": int(time.time() * 1000),
            "msg_type": 1,
            "sync_type": 0,
            "sync_id": "",
            "v": "cd1755270722192e4536f605",
            "data": {
                "project_type": 1,
                "text": text,
                "rich_input_params": rich,
                "fsid": [],
                "quotes": [],
                "skills": [],
                "experts": [],
                "model_name": "auto",
                "model_display_name": "Auto",
                "think_mode": 3,
                "show_text": show_text,
                "premake_data": {},
                "custom_instructions": "",
                "memory_sign": True,
                "skill_dig_sign": True,
                "client_added": json.dumps(
                    added, ensure_ascii=False, separators=(",", ":")
                ),
            },
        }
        r = self.genflow("/wenchain/genflowpro/sendmsg", body)
        if (r.get("status") or {}).get("code") != 0:
            return None
        return {"session_id": session_id, "client_session_id": client_sid}

    def delete_session(self, session_id, client_session_id=None):
        return self.genflow(
            "/api/genflowpro/workspace/deletesession",
            {
                "session_id": session_id,
                "client_session_id": client_session_id or str(uuid.uuid4()),
            },
        )

    def browse_knowledge(self, times=3, interval=1.0):
        for _ in range(times):
            self.s.get(
                f"{BASE}/api/kukuknowledge/feed", params=dict(GENFLOW_QUERY), timeout=20
            )
            time.sleep(interval)


# ─────────────────────────── 真浏览器 ───────────────────────────

# 活动页静态资源域名 (活动页的 js/css 全在这里, 加载不了就不会出现签到按钮)。
# 2026-11 起这几个域名都 CNAME 到 *.a.bdydns.com (百度 GSLB), 有的出口的 DNS 解析这一跳总是 SERVFAIL;
# 而有的出口 (比如 maya-vm 的网关) 只放行它自己的 DNS 解析出来的 IP, 直接用 DoH 查到的 IP 会被拒连。
# 所以: 先用系统 DNS; 不行就用 DoH 拿到 CNAME 链, 再用系统 DNS 解析链上靠后的名字 (让出口认这个 IP),
# 最后把域名钉到这个 IP 上交给浏览器 (--host-resolver-rules), 浏览器自己就不用再解析了。
STATIC_HOSTS = (
    "staticplat.cdn.bcebos.com",
    "staticiot.cdn.bcebos.com",
    "efe-h2.cdn.bcebos.com",
)

# 在活动页里找前端 api 模块 (webpack), 返回 {导出名: 函数名} 映射
_JS_FIND_API = r"""() => {
  let req;
  self.webpackChunkprofit_center.push([[Symbol('kuku')], {}, (r) => { req = r; }]);
  window.__kukuReq = req;
  for (const id of Object.keys(req.m)) {
    const src = String(req.m[id]);
    if (!src.includes('postLotteryCommit') || !src.includes('httpPost')) continue;
    const m = src.match(/__webpack_require__\.d\(__webpack_exports__,\{([^;]*?)\}\)/);
    if (!m) continue;
    const map = {};
    for (const p of m[1].matchAll(/([\w$]+):function\(\)\{return ([\w$]+)\}/g)) map[p[2]] = p[1];
    if (map.httpPost) { window.__kukuApi = req(id); return {id, map}; }
  }
  // 2026-11 改版后: 请求封装在一个导出名全被压缩的模块里, 按用到的接口常量反查
  for (const id of Object.keys(req.m)) {
    const src = String(req.m[id]);
    if (!src.includes('API_LOTTERY_COMMIT') || !src.includes('setGlobalHtjConfig')) continue;
    const m = src.match(/\.d\([\w$]+,\{([^;]*?)\}\)/);
    if (!m) continue;
    const exp = {};
    for (const p of m[1].matchAll(/([\w$]+):function\(\)\{return ([\w$]+)\}/g)) exp[p[2]] = p[1];
    const map = {};
    const li = src.indexOf('API_LOTTERY_COMMIT');
    const before = src.slice(0, li);
    const defs = [...before.matchAll(/[,;]([\w$]+)=function\(\)\{/g)];
    if (defs.length && exp[defs[defs.length - 1][1]]) map.postLotteryCommit = exp[defs[defs.length - 1][1]];
    const api = Object.assign({}, req(id));
    // httpPost(apiDef, data, config): 用模块里同一个带反作弊拦截器的 axios 实例重建
    const axMod = src.match(/[\w$]+=\(0,([\w$]+)\.A\)\(([\w$]+)\.A\),/);
    const reqMap = {};
    for (const p of src.matchAll(/([\w$]+)=e\((\d+)\)/g)) reqMap[p[1]] = p[2];
    if (axMod && reqMap[axMod[1]] && reqMap[axMod[2]]) {
      const inst = req(reqMap[axMod[1]]).A(req(reqMap[axMod[2]]).A);
      api.__httpPost = async (def, data, cfg) => { const r = await inst.post(def.url, data || {}, cfg || {}); return r instanceof Error ? r : r.data; };
      map.httpPost = '__httpPost';
    }
    if (map.httpPost && map.postLotteryCommit) { window.__kukuApi = api; return {id, map}; }
  }
  return null;
}"""

_JS_CALL = r"""async ([fn, args]) => {
  try {
    const r = await window.__kukuApi[fn](...args);
    if (r instanceof Error) return {_err: String(r.message || r)};
    return r;
  } catch (e) { return {_err: String(e && e.message || e)}; }
}"""

_JS_FETCH = r"""async ([method, url, body, form]) => {
  try {
    const opt = {method, credentials: 'include', headers: {'X-Requested-With': 'XMLHttpRequest',
                 'Accept': 'application/json, text/plain, */*'}};
    if (body !== null) { opt.headers['Content-Type'] = 'application/json'; opt.body = JSON.stringify(body); }
    else if (form !== null) { opt.headers['Content-Type'] = 'application/x-www-form-urlencoded'; opt.body = new URLSearchParams(form).toString(); }
    const r = await fetch(url, opt);
    const t = await r.text();
    try { return JSON.parse(t); } catch (e) { return {_http: r.status, _text: t.slice(0, 300)}; }
  } catch (e) { return {_err: String(e && e.message || e)}; }
}"""


# 每个静态域名最后钉到了哪个 IP、怎么来的; 打不开活动页时写进报错
STATIC_RESOLVE = {}


def _doh(host):
    """DNS over HTTPS 查 A 记录, 返回 (CNAME 链上的名字, IP 列表); 只在系统 DNS 解析失败时用。"""
    for url, hdr in (
        ("https://dns.google/resolve", {}),
        ("https://cloudflare-dns.com/dns-query", {"accept": "application/dns-json"}),
    ):
        try:
            j = requests.get(url, params={"name": host, "type": "A"}, headers=hdr, timeout=10).json()
            ans = j.get("Answer") or []
            chain = [a["data"].rstrip(".") for a in ans if a.get("type") == 5]
            ips = [a["data"] for a in ans if a.get("type") == 1]
            if ips:
                return chain, ips
        except Exception:
            continue
    return [], []


def _sys_ipv4(host, tries=2, gap=1.5):
    """用系统 DNS 解析 IPv4, 失败返回 None。"""
    import socket

    for i in range(tries):
        try:
            for info in socket.getaddrinfo(host, 443, socket.AF_INET, socket.SOCK_STREAM):
                return info[4][0]
        except OSError:
            pass
        if i + 1 < tries:
            time.sleep(gap)
    return None


def _resolver_rules():
    rules = []
    STATIC_RESOLVE.clear()
    for h in STATIC_HOSTS:
        ip, via = _sys_ipv4(h), "系统 DNS"
        if not ip:
            chain, doh_ips = _doh(h)
            for name in reversed(chain):  # 从链尾往前, 用系统 DNS 解析, 让出口放行这个 IP
                ip = _sys_ipv4(name)
                if ip:
                    via = f"系统 DNS 解析不了, 改解析 CNAME {name}"
                    break
            if not ip and doh_ips:
                ip, via = doh_ips[0], "只有 DoH 查到, 出口可能拒连"
        STATIC_RESOLVE[h] = (ip, via if ip else "系统 DNS 和 DoH 都解析失败")
        print(f"  {C.D}· 静态资源 {h} → {ip or '-'} ({STATIC_RESOLVE[h][1]}){C.X}", file=sys.stderr)
        if ip:  # 系统 DNS 能解析也钉上: 浏览器自己再解析一次时可能又碰上 SERVFAIL
            rules.append(f"MAP {h} {ip}")
    return ", ".join(rules)


def _load_fail_reason(failed):
    """活动页没出签到按钮时, 把静态资源加载失败的情况拼成一句人能看懂的话。"""
    import collections

    cnt = collections.Counter(failed)
    parts = [f"{h} {err} ×{n}" for (h, err), n in cnt.most_common(4)]
    res = [f"{h}→{ip or '无'}({via})" for h, (ip, via) in STATIC_RESOLVE.items() if h in {k[0] for k in cnt}]
    msg = "活动页 45 秒内没出现签到按钮"
    if parts:
        msg += "，静态资源加载失败：" + "；".join(parts)
        if res:
            msg += "。解析情况：" + "；".join(res)
    else:
        msg += "，静态资源都加载了，可能是页面改版或接口慢"
    return msg


class Browser:
    """Playwright 真浏览器: 带 Cookie 打开活动页, 用前端自己的请求实例发写请求。"""

    def __init__(self, cookie, headless=True):
        self.cookie = cookie
        self.headless = headless
        self.pw = self.browser = self.ctx = self.page = None
        self.api = {}
        self.signin_resp = None

    def _cookies(self):
        out = []
        for part in self.cookie.split(";"):
            if "=" not in part:
                continue
            k, v = part.strip().split("=", 1)
            if k.strip():
                out.append({"name": k.strip(), "value": v.strip(), "domain": ".baidu.com", "path": "/"})
        return out

    def start(self):
        from playwright.sync_api import sync_playwright

        args = ["--disable-blink-features=AutomationControlled", "--disable-dev-shm-usage"]
        if os.name == "posix" and hasattr(os, "geteuid") and os.geteuid() == 0:
            args.append("--no-sandbox")
        rules = _resolver_rules()
        if rules:
            args.append(f"--host-resolver-rules={rules}")
        self.pw = sync_playwright().start()
        try:  # 新版 headless (完整 chromium), 指纹比 headless shell 更接近真人
            self.browser = self.pw.chromium.launch(headless=self.headless, channel="chromium", args=args)
        except Exception:
            self.browser = self.pw.chromium.launch(headless=self.headless, args=args)
        ua = self.browser.version  # e.g. 147.0.7727.15
        ua = (
            "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
            f"Chrome/{ua.split('.')[0]}.0.0.0 Safari/537.36"
        )
        self.ctx = self.browser.new_context(
            user_agent=ua,
            viewport={"width": 1440, "height": 900},
            locale="zh-CN",
            timezone_id="Asia/Shanghai",
        )
        self.ctx.add_cookies(self._cookies())
        self.page = self.ctx.new_page()
        failed = []
        self.page.on(
            "requestfailed",
            lambda r: failed.append(
                (urllib.parse.urlparse(r.url).hostname, (r.failure or "").split(" ")[0])
            ) if r.resource_type in ("script", "stylesheet") else None,
        )
        self.page.goto(ACT_URL, wait_until="domcontentloaded", timeout=60000)
        try:
            self.page.wait_for_selector("button.pc-sign-btn", timeout=45000)
        except Exception as e:
            if "Timeout" not in type(e).__name__:
                raise
            raise RuntimeError(_load_fail_reason(failed)) from None
        self.page.wait_for_timeout(2500)
        found = self.page.evaluate(_JS_FIND_API)
        if not found:
            raise RuntimeError("活动页里没找到前端 api 模块, 页面可能改版了")
        self.api = found["map"]
        return self

    def js_token(self):
        tok = self.page.evaluate("() => window.jsToken || null")
        if not tok and "getJsToken" in self.api:
            self.call("getJsToken")
            tok = self.page.evaluate("() => window.jsToken || null")
        return tok or ""

    def button_text(self):
        try:
            return self.page.locator("button.pc-sign-btn").first.inner_text().strip()
        except Exception:
            return ""

    def click_signin(self):
        """点「立即签到」并从 network 捞 signin 的响应; 按钮显示已签时返回 None。"""
        txt = self.button_text()
        if not txt or "已签" in txt:
            return None
        with self.page.expect_response(
            lambda r: "/act/v2/kukuai30/signin" in r.url, timeout=30000
        ) as info:
            self.page.locator("button.pc-sign-btn").first.click()
        resp = info.value
        try:
            j = resp.json()
        except Exception:
            j = {"_http": resp.status, "_text": (resp.text() or "")[:300]}
        self.signin_resp = j
        self.page.wait_for_timeout(1500)
        return j

    def call(self, name, *args):
        """调用前端 api 模块里的函数 (如 httpPost / postLotteryCommit)。"""
        key = self.api.get(name)
        if not key:
            return {"_err": f"前端没有 {name}"}
        return self.page.evaluate(_JS_CALL, [key, list(args)])

    def post(self, path, params=None, data=None):
        """走前端 httpPost: urlMap 里的接口由前端拦截器补真实 jt / jsToken / js_env。"""
        return self.call("httpPost", {"url": path}, data or {}, {"params": params or {}})

    def fetch(self, method, path, params=None, body=None, form=None):
        url = path if path.startswith("http") else BASE + path
        if params:
            url += ("&" if "?" in url else "?") + urllib.parse.urlencode(params)
        return self.page.evaluate(_JS_FETCH, [method, url, body, form])

    def close(self):
        for obj, fn in ((self.ctx, "close"), (self.browser, "close"), (self.pw, "stop")):
            try:
                if obj:
                    getattr(obj, fn)()
            except Exception:
                pass


class BrowserKuku(Kuku):
    """查询沿用 Kuku (requests); 签到、领奖、补签、抽奖、任务上报全部走真浏览器。"""

    def __init__(self, cookie, headless=True):
        super().__init__(cookie)
        b = Browser(cookie, headless=headless)
        try:
            self.b = b.start()
        except Exception:
            b.close()  # 不关的话重试时 sync_playwright 会报 "inside the asyncio loop", 把真正的错误盖掉
            raise

    def js_token(self):
        return self.b.js_token()

    def signin(self):
        r = self.b.click_signin()
        if r is None:  # 按钮不可点 (已签/改版), 退回前端请求实例
            r = self.b.post("/act/v2/kukuai30/signin", {"tid": TID})
        return r

    def claimreward(self, day):
        return self.b.post("/act/v2/kukuai30/claimreward", {"tid": TID, "day": day})

    def makeuptask(self, date, platform="web"):
        return self.b.post(
            "/act/v2/kukuai30/makeuptask", {"tid": TID, "date": date, "platform": platform}
        )

    def lottery_draw(self, cnt=1):
        return self.b.call("postLotteryCommit", {"tid": LOTTERY_TID, "cnt": cnt})

    def genflow(self, path, body=None, extra=None):
        q = dict(GENFLOW_QUERY)
        q.update(self.account())
        if extra:
            q.update(extra)
        return self.b.fetch("POST", path, q, body=body or {})

    def task_complete(self, task_from, event_type, task_id_str, session_id=None):
        body = {
            "task_from": task_from,
            "event_type": event_type,
            "task_id_str": task_id_str,
            "app_id": APP_ID,
            "clienttype": CLIENTTYPE,
            "version": VERSION,
        }
        if session_id:
            body["session_id"] = session_id
        extra = {}
        tok = self.js_token()
        if tok:  # 没拿到就整个省略, 不传空串
            extra["jsToken"] = tok
        return self.genflow("/api/genflowpro/activity/taskcomplete", body, extra=extra)

    def browse_knowledge(self, times=3, interval=1.0):
        for _ in range(times):
            self.b.fetch("GET", "/api/kukuknowledge/feed", dict(GENFLOW_QUERY))
            time.sleep(interval)

    def close(self):
        self.b.close()


def make_client(cookie):
    """按 KUKU_MODE 建客户端; 浏览器起不来时报错, 不悄悄退回伪造参数的 HTTP。"""
    if MODE == "http":
        return Kuku(cookie)
    return BrowserKuku(cookie, headless=os.environ.get("KUKU_HEADFUL") != "1")


def wait(tag):
    d = random.uniform(*DELAY)
    print(f"  {C.D}· 等待 {d:.1f}s ({tag}){C.X}")
    time.sleep(d)


def _cleanup_tail(k, sess):
    if not sess:
        return ""
    ok_del = k.delete_session(sess["session_id"], sess["client_session_id"]).get("errno") == 0
    return " · 会话已清理" if ok_del else " · 会话清理失败"


def do_sign(k, home):
    section("每日签到")
    if home.get("signed_today"):
        ok("今日已签到，跳过")
        RESULT["sign"] = "already"
        return
    r = k.signin()
    if r.get("errno") == 0:
        ok(f"签到成功: {json.dumps(r, ensure_ascii=False)[:120]}")
        RESULT["sign"] = "ok"
    else:
        bad(f"签到失败: {errtext(r)}")
        RESULT["sign"] = "fail"


def do_claim(k, home):
    section("领取连签奖励")
    # 以服务端 continuous_awards 的 state 为准, 不再依赖语义不明的 continuous_days
    targets = []
    for a in home.get("continuous_awards") or []:
        d = int(a.get("day") or 0)
        st = int(a.get("state") or 0)
        # state=2 已领, state=1 可领
        if st != 1:
            continue
        targets.append((d, a.get("prize") or ""))
    if not targets:
        skip("没有可领取的连签奖励")
        return
    for d, prize in targets:
        wait(f"领取连签 {d} 天奖励")
        r = k.claimreward(d)
        if r.get("errno") == 0:
            ok(f"连签 {d} 天 {pad(prize, 16)} 领取成功")
            RESULT["claims"].append(f"连签{d}天 {prize} 已领")
        else:
            bad(f"连签 {d} 天领取失败: {errtext(r)}")


def do_makeup(k, home):
    section("补签")
    dates = home.get("makeup_dates") or []
    if not dates:
        skip("没有可补签的日期")
        return
    for d in dates:
        wait(f"补签 {d}")
        t = k.makeuptask(d)
        task = (t.get("data") or {}).get("task") or {}
        if t.get("errno") != 0 or not task:
            bad(f"{d} 取任务失败: {errtext(t)}")
            continue
        ttype = str(task.get("task_type"))
        label = task.get("task_name") or ttype
        task_from = task.get("task_from") or "kuku_signin_30_makeup"
        sess = None
        if ttype == "251":
            k.browse_knowledge()
            r = k.task_complete(
                task_from, "VIEW_KNOWLEDGE_SQUARE", task.get("task_id_str")
            )
        else:
            sess = k.new_chat()
            if not sess:
                bad(f"{d} 建会话失败")
                continue
            r = k.task_complete(
                task_from,
                "CONVERSATION_DAILY_TASK",
                task.get("task_id_str"),
                session_id=sess["session_id"],
            )
        if r.get("errno") == 0:
            ok(f"{d}  {pad(label, 24)} 核销成功{_cleanup_tail(k, sess)}")
            RESULT["tasks"].append(f"补签{d} {label} 成功")
        else:
            bad(
                f"{d}  {pad(label, 24)} 核销失败: {errtext(r)}"
            )


def do_tasks(k):
    section("做任务")
    j = k.tasklist()
    if j.get("errno") != 0:
        bad(f"拉取任务列表失败: {errtext(j)}")
        return
    for t in j["result"]["list"]:
        ttype = str(t["task_type"])
        name = t.get("task_name") or ttype
        done, cap = t.get("task_finish_count", 0), t.get("task_count_max", 1)
        if ttype not in AUTO_TASKS:
            skip(
                f"{pad(name, 26)} {done}/{cap}  {MANUAL_TASKS.get(ttype, '需人工完成')}"
            )
            continue
        if done >= cap:
            skip(f"{pad(name, 26)} {done}/{cap}  已完成")
            continue
        kind = AUTO_TASKS[ttype][0]
        for i in range(done, cap):
            wait(f"任务 {name}")
            sess = None
            if kind == "knowledge":
                k.browse_knowledge()
                r = k.task_complete(
                    "kuku_signin_30_web", "VIEW_KNOWLEDGE_SQUARE", t["task_id_str"]
                )
            else:
                sess = k.new_chat()
                if not sess:
                    bad(f"{pad(name, 26)} 建会话失败")
                    break
                r = k.task_complete(
                    "kuku_signin_30_web",
                    "CONVERSATION_DAILY_TASK",
                    t["task_id_str"],
                    session_id=sess["session_id"],
                )
            if r.get("errno") == 0:
                ok(f"{pad(name, 26)} {i}/{cap} → {i + 1}/{cap}{_cleanup_tail(k, sess)}")
                RESULT["tasks"].append(f"{name} {i + 1}/{cap}")
            else:
                bad(f"{pad(name, 26)} 上报失败: {errtext(r)}")
                break


def do_lottery(k):
    section("抽奖")
    cnt = (k.lottery_cnt().get("data") or {}).get("lottery_cnt", 0)
    if not cnt:
        skip("没有可用的抽奖次数")
        return
    for i in range(cnt):
        wait(f"抽奖 {i + 1}/{cnt}")
        r = k.lottery_draw(1)
        if r.get("errno") != 0:
            bad(f"第 {i + 1} 次失败: {errtext(r)}")
            break
        for item in r.get("data") or []:
            gift = item.get("gift") or {}
            if item.get("hit"):
                desc = gift.get("goods_description") or ""
                name = gift.get("title") or "中奖"
                ok(f"第 {i + 1}/{cnt} 次: {name}{' · ' + desc if desc else ''}")
                RESULT["lottery"].append(f"{name}{(' ' + desc) if desc else ''}")
            else:
                skip(f"第 {i + 1}/{cnt} 次: 未中奖")


def load_cookie():
    env = os.environ.get("KUKU_COOKIE")
    if env and env.strip():
        return env.strip()
    if COOKIE_FILE.exists():
        txt = COOKIE_FILE.read_text(encoding="utf-8").strip()
        if txt:
            return txt
    raise SystemExit(f"未找到 cookie: 设置环境变量 KUKU_COOKIE, 或写入 {COOKIE_FILE}")


def write_summary():
    lines = []
    if RESULT["account"]:
        lines.append("**账号状态**")
        for k_, v_ in RESULT["account"]:
            lines.append(f"- {k_}: {v_}")
    a = RESULT["sign"]
    if a == "ok":
        lines.append("- 签到: ✅ 成功")
    elif a == "already":
        lines.append("- 签到: 🔄 今日已签")
    elif a == "fail":
        lines.append("- 签到: ❌ 失败")
    if RESULT["claims"]:
        lines.append("- 连签奖励: " + "；".join(RESULT["claims"]))
    if RESULT["tasks"]:
        lines.append("- 任务: " + "；".join(RESULT["tasks"]))
    if RESULT["lottery"]:
        lines.append("- 抽奖: " + "；".join(RESULT["lottery"]))
    elif a is not None:
        lines.append("- 抽奖: 无中奖或无可抽次数")
    if RESULT.get("risk"):
        lines.append("- 风控: ⚠️ 接口返回 8002「账号异常，无法参与活动」，是账号/出口 IP 被风控，不是 Cookie 失效")
    if RESULT["errors"]:
        lines.append("- 错误: " + "；".join(strip_reqid(e) for e in RESULT["errors"][:8]))
    out = "\n".join(lines) or "本次运行无结果输出"
    try:
        SUMMARY_FILE.write_text(out, encoding="utf-8")
    except Exception:
        pass
    return out


def main():
    t0 = time.time()
    banner()
    try:
        cookie = load_cookie()
    except SystemExit as e:
        RESULT["fatal"] = str(e)
        print(f"{C.R}{e}{C.X}")
        write_summary()
        sys.exit(1)
    try:
        k = make_client(cookie)
        print(f"  {C.D}· 模式: {MODE}{C.X}")
    except Exception as e:
        RESULT["fatal"] = f"浏览器启动或打开活动页失败: {type(e).__name__}: {strip_reqid(e)[:200]}"
        bad(RESULT["fatal"])
        write_summary()
        sys.exit(1)

    try:
        home = (k.homepage().get("data")) or {}
    except Exception as e:
        home = {}
        RESULT["fatal"] = f"获取首页数据异常: {e}"

    if not home:
        bad("获取账号状态失败: Cookie 可能已失效或接口异常")
        RESULT["fatal"] = RESULT["fatal"] or "首页数据为空, Cookie 可能失效"
    else:
        section("账号状态")
        kv("今日签到", "已签" if home.get("signed_today") else "未签")
        kv("可补签", "、".join(home.get("makeup_dates") or []) or "无")
        kv(
            "下一档奖励",
            f"{home.get('next_reward_award') or '-'} (还需 {home.get('next_reward_days', 0)} 天)",
        )
        RESULT["account"] = [
            ("今日签到", "已签" if home.get("signed_today") else "未签"),
            (
                "下一档奖励",
                f"{home.get('next_reward_award') or '-'} (还需 {home.get('next_reward_days', 0)} 天)",
            ),
        ]
        for step_name, step_fn in [
            ("每日签到", lambda: do_sign(k, home)),
            ("领取连签奖励", lambda: do_claim(k, home)),
            ("补签", lambda: do_makeup(k, home)),
            ("做任务", lambda: do_tasks(k)),
            ("抽奖", lambda: do_lottery(k)),
        ]:
            try:
                step_fn()
            except Exception as e:
                bad(f"{step_name}异常: {e}")

    try:
        home2 = (k.homepage().get("data")) or {}
    except Exception:
        home2 = {}
    if home2:
        section("结果")
        kv("今日签到", "已签" if home2.get("signed_today") else "未签")
        kv("可补签", "、".join(home2.get("makeup_dates") or []) or "无")
        kv(
            "下一档奖励",
            f"{home2.get('next_reward_award') or '-'} (还需 {home2.get('next_reward_days', 0)} 天)",
        )
        # 用运行后的真实状态覆盖, 避免汇总显示运行前的旧值
        RESULT["account"] = [
            ("今日签到", "已签" if home2.get("signed_today") else "未签"),
            (
                "下一档奖励",
                f"{home2.get('next_reward_award') or '-'} (还需 {home2.get('next_reward_days', 0)} 天)",
            ),
        ]

    if hasattr(k, "close"):
        k.close()

    summary = write_summary()
    print(f"\n{C.B}▌ 汇总{C.X}\n{summary}")
    print(f"\n  {C.D}耗时 {time.time() - t0:.1f}s{C.X}\n")

    if RESULT.get("risk") and os.environ.get("GITHUB_ACTIONS") == "true":
        print("::warning::库库返回 8002「账号异常，无法参与活动」(风控)，不是签到脚本失败")

    # 核心判定: 最终未签到 => 非零退出; 只是被风控 (8002) 时用 EXIT_RISK, workflow 打 warning
    final_signed = bool(home2.get("signed_today")) if home2 else False
    if RESULT["fatal"]:
        sys.exit(1)
    if not final_signed:
        sys.exit(EXIT_RISK if RESULT.get("risk") else 1)


if __name__ == "__main__":
    main()
