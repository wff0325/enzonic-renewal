#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Enzonic 免费机器人自动签到（续期）脚本
面板: https://beta.panel.enzonic.com

机制（已实测确认）
-----------------
Enzonic 的免费 Discord 机器人是「签到制」：
  · 每次签到把在线计时器重置为 7 天（renew_days=7，max_days=7）
  · 两次签到之间冷却 12 小时（cooldown_hours=12），冷却期内按钮不可点
  · 超过 7 天没签到，机器人离线，需要重新签到才能启动

两个关键限制（决定了本脚本的架构）
-------------------------------
1. 登录走 Clerk：账号密码 + 【新设备邮箱验证码】。
   验证码邮件发到该账号绑定的临时邮箱，本脚本可直接调该邮箱的接口
   自动取码（ENZ_MAIL_TOKEN），因此可以完全无人值守登录；
   同时仍然支持「登录一次 → 保存 state.json → 之后复用会话」以省掉登录步骤。
2. 签到接口明确拒绝 API 密钥：
       POST /api/client/servers/{id}/bot/renew
       -> 403 {"error":"Keep your bot online from the panel website or the
                    Enzonic app.","reason":"api_key_not_allowed"}
   但 API 密钥可以【读】状态（GET 同一路径）。因此本脚本用 API 密钥做
   免浏览器的前置判断（省掉 90% 的无谓浏览器启动），真正签到仍走浏览器会话。

用法
----
1) 首次登录（有 ENZ_MAIL_TOKEN 时全自动，否则弹出浏览器让你手填验证码）：
       python enz_renew.py --login
   成功后生成 state.json，以后不用再登录。

2) 日常签到：
       python enz_renew.py

3) 只看状态（不签到）：
       python enz_renew.py --status

环境变量（也可写进同目录 .env）
-----------------------------
ENZ_API_KEY        API 密钥（hydro_ 开头），仅用于读状态 / 前置判断
ENZ_EMAIL          账号（首次登录用）
ENZ_PASSWORD       密码
ENZ_SERVER         服务器 ID，默认 73305716
ENZ_STATE          state.json 路径，默认脚本同目录
ENZ_STATE_B64      base64 的 state.json（CI Secret 用）
ENZ_OTP            邮箱验证码（可选；不填则走自动取码/交互输入）
ENZ_MAIL_TOKEN     临时邮箱的地址 JWT —— 配了就能自动收验证码，实现全自动登录
ENZ_MAIL_API       邮箱接口地址，默认 https://mailapi.431234.xyz
ENZ_HEADLESS       true/false，默认 false
ENZ_BROWSER_CHANNEL chrome / msedge，默认自动探测
ENZ_PROXY          代理，如 http://127.0.0.1:1081
TG_BOT_TOKEN       Telegram 通知
TG_CHAT_ID         Telegram 通知

退出码：0 = 签到成功或未到时间；1 = 失败
"""

import base64
import email
import json
import os
import re
import sys
import time
from email import policy

# ---------------------------------------------------------------- 配置

def _load_dotenv():
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
    if not os.path.exists(path):
        return
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                k, v = k.strip(), v.strip().strip('"').strip("'")
                if k and v and not os.environ.get(k):
                    os.environ[k] = v
    except Exception:
        pass


_load_dotenv()

HERE = os.path.dirname(os.path.abspath(__file__))
BASE_URL = "https://beta.panel.enzonic.com"

API_KEY = os.environ.get("ENZ_API_KEY", "").strip()
EMAIL = os.environ.get("ENZ_EMAIL", "").strip()
PASSWORD = os.environ.get("ENZ_PASSWORD", "").strip()
SERVER_ID = os.environ.get("ENZ_SERVER", "73305716").strip()
STATE_PATH = os.environ.get("ENZ_STATE") or os.path.join(HERE, "state.json")
STATE_B64 = os.environ.get("ENZ_STATE_B64", "").strip()
OTP_ENV = os.environ.get("ENZ_OTP", "").strip()
MAIL_TOKEN = os.environ.get("ENZ_MAIL_TOKEN", "").strip()
MAIL_API = (os.environ.get("ENZ_MAIL_API") or
            "https://mailapi.431234.xyz").rstrip("/")
HEADLESS = os.environ.get("ENZ_HEADLESS", "false").lower() in ("1", "true", "yes")
CHANNEL = os.environ.get("ENZ_BROWSER_CHANNEL", "").strip()
PROXY = os.environ.get("ENZ_PROXY", "").strip()
if not PROXY and os.environ.get("IS_PROXY", "").lower() == "true":
    # 兼容 setup_proxy.sh（sing-box）导出的变量：IS_PROXY=true + PROXY_SERVER=socks5://...
    PROXY = os.environ.get("PROXY_SERVER") or "socks5://127.0.0.1:1080"
TG_BOT_TOKEN = os.environ.get("TG_BOT_TOKEN", "").strip()
TG_CHAT_ID = os.environ.get("TG_CHAT_ID", "").strip()
# Telegram Bot API 反代地址（国内/被墙环境用），留空则用官方地址。
# 用法：BASE/bot<token>/sendMessage，与官方路径结构一致。
TG_API_BASE = (os.environ.get("TG_API_BASE", "").strip()
               or "https://api.telegram.org").rstrip("/")

BOT_URL = f"{BASE_URL}/s/{SERVER_ID}/bot"
SIGNIN_URL = f"{BASE_URL}/sign-in"
API_BOT = f"{BASE_URL}/api/client/servers/{SERVER_ID}/bot"

SEL_BTN = '[data-testid="bot-renew-btn"]'
SEL_HINT = '[data-testid="bot-hint"]'

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36 Edg/131.0.0.0")

try:
    from patchright.sync_api import sync_playwright
    ENGINE = "patchright"
except ImportError:
    from playwright.sync_api import sync_playwright
    ENGINE = "playwright"


def log(msg):
    print(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}", flush=True)


# ---------------------------------------------------------------- Telegram

def notify(title, lines):
    if not (TG_BOT_TOKEN and TG_CHAT_ID):
        log("Telegram 未配置，跳过通知")
        return
    text = f"<b>{title}</b>\n━━━━━━━━━━━━━━\n" + "\n".join(lines)
    url = f"{TG_API_BASE}/bot{TG_BOT_TOKEN}/sendMessage"
    try:
        import requests
        # 通知直连，不走 ENZ_PROXY：签到节点常把 Telegram 也拦了
        r = requests.post(url, json={"chat_id": TG_CHAT_ID, "text": text,
                                     "parse_mode": "HTML",
                                     "disable_web_page_preview": True}, timeout=20)
        if r.status_code == 200:
            log("Telegram 通知已发送")
        else:
            plain = re.sub(r"<[^>]+>", "", text)
            r2 = requests.post(url, json={"chat_id": TG_CHAT_ID, "text": plain}, timeout=20)
            log(f"Telegram HTML 失败({r.status_code})，回退纯文本"
                + ("成功" if r2.status_code == 200 else f"也失败({r2.status_code}) {r2.text[:120]}"))
    except Exception as e:
        log(f"Telegram 通知异常: {e}")


# ---------------------------------------------------------------- API（只读）

def api_status():
    """用 API 密钥读签到状态；不可用返回 None"""
    if not API_KEY:
        return None
    try:
        import requests
        proxies = {"http": PROXY, "https": PROXY} if PROXY else None
        r = requests.get(API_BOT, headers={"Authorization": f"Bearer {API_KEY}",
                                          "Accept": "application/json",
                                          "User-Agent": UA},
                         timeout=20, proxies=proxies)
        if r.status_code != 200:
            log(f"API 读状态失败 HTTP {r.status_code}: {r.text[:160]}")
            return None
        return r.json()
    except Exception as e:
        log(f"API 读状态异常: {e}")
        return None


def fmt_ts(iso):
    """2026-12-21T07:52:52+00:00 -> 2026-12-21 15:52 (UTC+8)"""
    if not iso:
        return "未知"
    try:
        from datetime import datetime, timedelta, timezone
        dt = datetime.fromisoformat(iso).astimezone(timezone(timedelta(hours=8)))
        return dt.strftime("%Y-%m-%d %H:%M")
    except Exception:
        return iso


def describe(js):
    r = js.get("renewal") or {}
    return {
        "state": r.get("state"),
        "expires": fmt_ts(r.get("expires_at")),
        "expires_raw": r.get("expires_at"),
        "can_renew": bool(r.get("can_renew")),
        "next": fmt_ts(r.get("next_renew_at")),
        "days_left": round((r.get("seconds_left") or 0) / 86400, 1),
        "renew_days": r.get("renew_days"),
        "cooldown_hours": r.get("cooldown_hours"),
    }


# ---------------------------------------------------------------- 浏览器

def detect_channel():
    if CHANNEL:
        return CHANNEL
    if sys.platform == "win32":
        for ch, p in (("msedge", r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"),
                      ("chrome", r"C:\Program Files\Google\Chrome\Application\chrome.exe"),
                      ("chrome", r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe")):
            if os.path.exists(p):
                return ch
        return None
    import shutil
    if shutil.which("google-chrome") or shutil.which("google-chrome-stable"):
        return "chrome"
    if shutil.which("microsoft-edge"):
        return "msedge"
    return None


def restore_state_file():
    if os.path.exists(STATE_PATH) or not STATE_B64:
        return
    try:
        with open(STATE_PATH, "wb") as f:
            f.write(base64.b64decode(STATE_B64))
        log(f"已从 ENZ_STATE_B64 还原会话 -> {STATE_PATH}")
    except Exception as e:
        log(f"还原 ENZ_STATE_B64 失败: {e}")


def _mail_host():
    try:
        return MAIL_API.split("//")[-1].split("/")[0]
    except Exception:
        return ""


def proxy_cfg():
    """浏览器代理配置。
    邮箱接口（workers.dev）在部分节点上会被拦（ERR_CONNECTION_CLOSED），
    而它本来直连就通，所以加进 bypass 列表让它走直连，其余流量走代理。"""
    if not PROXY:
        return None
    cfg = {"server": PROXY}
    host = _mail_host()
    if host:
        cfg["bypass"] = host
    return cfg


def launch(p):
    proxy = proxy_cfg()
    if PROXY:
        log(f"代理已启用: {PROXY}（邮箱 {_mail_host()} 走直连）")
    else:
        log("代理未启用，直连")
    channel = detect_channel()
    if channel:
        try:
            b = p.chromium.launch(channel=channel, headless=HEADLESS,
                                  args=["--disable-infobars"], proxy=proxy)
            log(f"浏览器: {ENGINE} + {channel} (headless={HEADLESS})")
            return b
        except Exception as e:
            log(f"{channel} 启动失败，改用内置 Chromium: {str(e)[:120]}")
    b = p.chromium.launch(headless=HEADLESS,
                          args=["--no-sandbox", "--disable-blink-features=AutomationControlled"],
                          proxy=proxy)
    log(f"浏览器: {ENGINE} + 内置 Chromium (headless={HEADLESS})")
    return b


# ---------------------------------------------------------------- 临时邮箱取验证码
#
# 验证码邮件来自 Enzonic <notifications@enzonic.com>，主题：
#     "186970 is your verification code"
# 注意别和另一种邮件搞混：
#     no-reply@enzonic.com / "Your Enzonic confirmation code"  <- 账号邮箱验证，不是登录码
#
# 邮箱接口（cloudflare_temp_email 系）：
#     GET {MAIL_API}/api/mails?limit=N&offset=0
#     Authorization: Bearer <地址 JWT>
# 该域名在本机 curl 里 DNS 解析不了，但 Chromium 能通，所以用浏览器上下文发请求。

OTP_SUBJECT_RE = re.compile(r"(\d{6})\s+is your verification code", re.I)


def extract_code(raw):
    """从邮件原文里抠出 6 位登录验证码"""
    try:
        msg = email.message_from_string(raw, policy=policy.default)
    except Exception:
        return None

    subj = str(msg.get("Subject") or "")
    frm = str(msg.get("From") or "")
    m = OTP_SUBJECT_RE.search(subj)
    if m:
        return m.group(1)

    # 兜底：只有确认是 Clerk 的验证码邮件才从正文里找，避免抓到 confirmation code
    if "notifications@enzonic.com" not in frm and "verification code" not in subj.lower():
        return None
    for part in msg.walk():
        if part.get_content_type() != "text/plain":
            continue
        try:
            body = part.get_content()
        except Exception:
            continue
        mm = re.search(r"(?<!\d)(\d{6})(?!\d)", body or "")
        if mm:
            return mm.group(1)
    return None


class MailBox:
    """独立上下文拉取临时邮箱，避免把 Authorization 头带到面板请求上"""

    def __init__(self, browser):
        self.ctx = browser.new_context(
            extra_http_headers={"Authorization": f"Bearer {MAIL_TOKEN}",
                                "Accept": "application/json"})
        self.page = self.ctx.new_page()
        self.page.set_default_timeout(30000)

    def _mails(self, limit=6):
        self.page.goto(f"{MAIL_API}/api/mails?limit={limit}&offset=0", timeout=40000)
        data = json.loads(self.page.locator("body").inner_text())
        return data.get("results") or []

    def latest_id(self):
        try:
            ms = self._mails(1)
            return ms[0]["id"] if ms else 0
        except Exception as e:
            log(f"读取邮箱基线失败: {str(e)[:120]}")
            return 0

    def wait_code(self, after_id, timeout=180):
        """等 id > after_id 的新验证码邮件"""
        log(f"等待验证码邮件（基线 id={after_id}）...")
        start = time.time()
        while time.time() - start < timeout:
            try:
                for m in self._mails(6):
                    if m.get("id", 0) <= after_id:
                        continue
                    code = extract_code(m.get("raw") or "")
                    if code:
                        log(f"收到验证码: {code}（邮件 id={m['id']}）")
                        return code
            except Exception as e:
                log(f"拉取邮件失败: {str(e)[:120]}")
            time.sleep(4)
        log(f"等验证码超时（{timeout}s）")
        return None

    def close(self):
        try:
            self.ctx.close()
        except Exception:
            pass


# ---------------------------------------------------------------- 登录

def _signed_out(page):
    """未登录判断。
    注意：面板是 SPA，未登录访问 /s/{id}/bot 时 URL 不会跳到 /sign-in，
    而是在原地渲染营销页 + Clerk 登录表单，所以必须看 DOM 而不是 URL。"""
    try:
        if "/sign-in" in page.url:
            return True
        try:
            el = page.locator("#identifier-field")
            if el.count() > 0 and el.first.is_visible():
                return True
        except Exception:
            pass
        txt = page.locator("body").inner_text()
        return ("登录或创建账户" in txt) or ("Sign in to Enzonic" in txt)
    except Exception:
        return True


def login(page, ctx, mailbox=None):
    if not (EMAIL and PASSWORD):
        log("缺少 ENZ_EMAIL / ENZ_PASSWORD，无法登录")
        return False

    log("打开登录页...")
    page.goto(SIGNIN_URL, wait_until="domcontentloaded", timeout=60000)
    time.sleep(6)

    # 关键：先记下邮箱当前最新邮件 id，之后只认比它更新的那封，
    # 否则会把上一次的旧验证码填进去。
    baseline = mailbox.latest_id() if mailbox else 0

    try:
        page.fill("#identifier-field", EMAIL, timeout=20000)
        time.sleep(0.5)
        page.click("button.cl-formButtonPrimary", timeout=15000)
        time.sleep(4)
        page.fill("#password-field", PASSWORD, timeout=20000)
        time.sleep(0.5)
        page.click("button.cl-formButtonPrimary", timeout=15000)
        log("已提交账号密码")
    except Exception as e:
        log(f"填写登录表单失败: {str(e)[:160]}")
        return False

    time.sleep(8)
    body = page.locator("body").inner_text()

    if "Check your email" in body or "验证码" in body:
        code = OTP_ENV
        if not code and mailbox:
            code = mailbox.wait_code(baseline) or ""
        if not code:
            if HEADLESS:
                log("需要邮箱验证码，但无头模式且未配置 ENZ_MAIL_TOKEN / ENZ_OTP")
                return False
            log(">>> 面板要求邮箱验证码，请查看邮箱后输入")
            try:
                code = input("验证码: ").strip()
            except EOFError:
                code = ""
        if not code:
            return False

        filled = False
        for sel in ('input[name="code"]', 'input[autocomplete="one-time-code"]',
                    'input[inputmode="numeric"]', ".cl-formFieldInput"):
            try:
                el = page.locator(sel).first
                if el.count() > 0 and el.is_visible():
                    el.fill(code)
                    filled = True
                    break
            except Exception:
                continue
        if not filled:
            log("找不到验证码输入框")
            return False
        time.sleep(0.8)
        for sel in ("button.cl-formButtonPrimary", 'button:has-text("CONTINUE")'):
            try:
                btn = page.locator(sel).first
                if btn.count() > 0 and btn.is_visible():
                    btn.click()
                    break
            except Exception:
                continue
        log("已提交验证码")
        time.sleep(12)

    for _ in range(30):
        if not _signed_out(page):
            break
        time.sleep(2)

    if _signed_out(page):
        log(f"登录失败，仍停留在 {page.url}")
        try:
            page.screenshot(path=os.path.join(HERE, "login_failed.png"))
        except Exception:
            pass
        return False

    log("登录成功")
    try:
        ctx.storage_state(path=STATE_PATH)
        log(f"会话已保存 -> {STATE_PATH}")
    except Exception as e:
        log(f"保存会话失败: {e}")
    return True


# ---------------------------------------------------------------- 页面状态

EXPIRY_RE = re.compile(r"在线至\s*(\d{1,2}月\d{1,2}日\s*\d{1,2}:\d{2})")
# 英文回退：面板按浏览器语言渲染，runner 默认 en-US 时是
# "left · online until Dec 28, 05:20 PM"（toLocaleString 格式随语言略有差异）
EXPIRY_EN_RE = re.compile(
    r"online until\s+([A-Za-z]{3,9}\.?\s+\d{1,2},?\s+\d{1,2}:\d{2}\s*(?:AM|PM)?)", re.I)


def page_status(page):
    st = {"until": "", "left": "", "hint": "", "ready": False, "cooldown": False}
    try:
        txt = page.locator("body").inner_text()
    except Exception:
        return st

    m = EXPIRY_RE.search(txt) or EXPIRY_EN_RE.search(txt)
    if m:
        st["until"] = m.group(1).strip()

    lines = [x.strip() for x in txt.split("\n")]
    for i, line in enumerate(lines):
        if ("剩余" in line and "在线至" in line) or \
           ("left" in line and "online until" in line.lower()):
            prev = [x for x in lines[max(0, i - 3):i] if x]
            if prev:
                st["left"] = prev[-1]
            break

    try:
        h = page.locator(SEL_HINT)
        if h.count() > 0:
            st["hint"] = h.inner_text().strip()
    except Exception:
        pass

    try:
        b = page.locator(SEL_BTN)
        if b.count() > 0 and b.is_visible():
            dis = b.get_attribute("disabled")
            cls = b.get_attribute("class") or ""
            st["ready"] = dis is None and "is-dwell" not in cls
    except Exception:
        pass

    if any(k in st["hint"] for k in ("下一次签到", "已续费", "Already renewed",
                                     "Next check-in opens", "最大", "maximum")):
        st["cooldown"] = True
    return st


# ---------------------------------------------------------------- 签到

def _btn_clickable(page):
    """按钮是否真的接收点击：可见 + 没 disabled + 命中测试落在按钮自己身上。"""
    try:
        btn = page.locator(SEL_BTN).first
        if not btn.is_visible() or btn.is_disabled():
            return False, ""
        # 命中测试：中心点 elementFromPoint 不是按钮本身说明被浮层挡住
        covered_by = btn.evaluate("""el => {
            const r = el.getBoundingClientRect();
            const x = r.left + r.width / 2, y = r.top + r.height / 2;
            const hit = document.elementFromPoint(x, y);
            if (!hit) return "null";
            if (el === hit || el.contains(hit)) return "";
            const d = hit.closest('[data-testid],[class],[role]');
            return (hit.tagName + (d && d.className ? '.' + String(d.className).slice(0, 40) : '')).slice(0, 80);
        }""")
        # 返回 "" 表示没遮挡；返回别的字符串是挡住它的元素
        return (not covered_by), covered_by
    except Exception as e:
        return False, str(e)[:80]


def dismiss_overlays(page):
    """关掉挡住签到按钮的浮层。返回关掉了几个。

    面板里会出现 .scrim.open 这类遮罩（通常是引导提示/公告/确认框），
    它会一直挂着拦截鼠标事件，force 点击也不会生效。
    处理顺序：点浮层里的关闭按钮 → 按 Esc → 直接移除遮挡 DOM 节点。
    """
    closed = 0
    scrims = page.locator(".scrim.open, [class*='scrim'][class*='open']")
    try:
        n = scrims.count()
    except Exception:
        return 0
    if n == 0:
        return 0

    # 先记录遮挡物的结构，方便日志里看清是什么
    try:
        info = scrims.first.evaluate("""el => {
            const txt = (el.innerText || '').trim().slice(0, 120);
            const kids = [...el.querySelectorAll('[role],[class]')]
                .slice(0, 8).map(k => k.tagName + '.' + String(k.className).slice(0, 30));
            return { cls: String(el.className).slice(0, 80), txt, kids };
        }""")
        log(f"检测到浮层: class={info.get('cls')} 文本={info.get('txt')}")
    except Exception:
        pass

    # 1) 浮层里的关闭类按钮
    for sel in ("button[aria-label*='lose' i]", "button[aria-label*='关闭']",
                "[class*='close' i] button", "button[class*='close' i]",
                "button:has-text('Got it')", "button:has-text('知道了')",
                "button:has-text('Close')", "button:has-text('关闭')"):
        try:
            cand = page.locator(sel)
            if cand.count() > 0 and cand.first.is_visible():
                cand.first.click(timeout=3000, force=True)
                log(f"浮层已关闭（{sel}）")
                closed += 1
                time.sleep(1)
                break
        except Exception:
            continue

    # 2) Esc
    if closed == 0:
        try:
            page.keyboard.press("Escape")
            time.sleep(1)
            if page.locator(".scrim.open").count() == 0:
                log("浮层已关闭（Esc）")
                closed += 1
        except Exception:
            pass

    # 3) 兜底：从 DOM 里移除遮挡节点（只移除 .scrim 类，不动按钮本身）
    if page.locator(".scrim.open").count() > 0:
        try:
            removed = page.evaluate("""() => {
                let n = 0;
                document.querySelectorAll('.scrim.open, [class*="scrim"][class*="open"]')
                  .forEach(e => { e.remove(); n++; });
                return n;
            }""")
            if removed:
                log(f"浮层无法正常关闭，已移除 {removed} 个遮挡节点")
                closed += removed
        except Exception:
            pass
    return closed


def click_renew(page):
    """三级降级点击。返回 True 表示已触发点击。

    面板按钮带脉冲动画，元素永不进入稳定状态，Playwright 默认 click 会一直等；
    有时还会有 toast/遮罩浮在按钮上。逐级降级：
      1. 等浮层消失 + force 点击（跳过稳定性等待，仍走真实鼠标事件）
      2. dispatch_event 直接派发 click 事件
      3. 先 JS 点一次，再补一次 force
    """
    btn = page.locator(SEL_BTN).first

    # 先等遮挡自己消失，最多 8 秒（有些提示会自动收）
    ok, who = _btn_clickable(page)
    for _ in range(4):
        if ok:
            break
        time.sleep(2)
        ok, who = _btn_clickable(page)

    # 还挡着就主动关浮层
    if not ok and who and "scrim" in who.lower():
        log(f"签到按钮被浮层遮挡（{who}），尝试关闭...")
        dismiss_overlays(page)
        time.sleep(1)
        ok, who = _btn_clickable(page)
        log(f"关闭浮层后: {'可点' if ok else '仍不可点（' + (who or '未知') + '）'}")

    attempts = [
        ("force-click", lambda: btn.click(timeout=8000, force=True)),
        ("dispatch-event", lambda: btn.dispatch_event("click", timeout=5000)),
        ("js-click", lambda: btn.evaluate("el => el.click()")),
    ]
    for name, fn in attempts:
        try:
            fn()
            log(f"已触发签到点击（{name}）")
            time.sleep(1)
            return True
        except Exception as e:
            log(f"  {name} 失败: {str(e)[:120]}")
            time.sleep(1)
    return False


def do_renew(page):
    st = page_status(page)
    log(f"页面状态: 剩余={st['left'] or '?'} 在线至={st['until'] or '?'} 提示={st['hint'][:70]}")

    if st["cooldown"]:
        return "SKIP", st
    if page.locator(SEL_BTN).count() == 0:
        return "SKIP", st

    log("等待签到按钮就绪（面板要求页面停留 min_dwell_seconds）...")
    ready = False
    for _ in range(60):
        st = page_status(page)
        if st["cooldown"]:
            return "SKIP", st
        if st["ready"]:
            ready = True
            break
        time.sleep(2)
    if not ready:
        log("按钮始终不可点")
        return False, st

    old_until = st["until"]
    old_raw = (api_status() or {}).get("renewal", {}).get("expires_at")
    log("点击「让我的机器人保持在线」...")
    if not click_renew(page):
        log("点击失败，签到未执行")
        try:
            page.screenshot(path=os.path.join(HERE, "login_failed.png"), full_page=True)
            log("已保存现场截图 login_failed.png")
        except Exception:
            pass
        return False, st

    # 结果以「到期时间真的变了」为准。只看提示语会误判：
    # 冷却期内点击返回 429，提示同样是「已续费…」
    for _ in range(30):
        time.sleep(2)
        if API_KEY:
            js = api_status()
            if js:
                now_raw = (js.get("renewal") or {}).get("expires_at")
                if old_raw and now_raw and now_raw != old_raw:
                    d = describe(js)
                    log(f"签到成功（API 确认）: {fmt_ts(old_raw)} -> {d['expires']}")
                    st.update({"until": d["expires"], "left": f"{d['days_left']} 天",
                               "hint": "已签到", "old_until": fmt_ts(old_raw)})
                    return True, st
        st2 = page_status(page)
        if st2["until"] and old_until and st2["until"] != old_until:
            log(f"签到成功: 在线至 {old_until} -> {st2['until']}")
            st2["old_until"] = old_until
            return True, st2
        if any(k in st2["hint"] for k in ("失败", "could not", "error")):
            log(f"签到报错: {st2['hint']}")
            return False, st2

    st["old_until"] = old_until
    log(f"未检测到明确结果，当前提示: {page_status(page)['hint'][:100]}")
    return False, st


# ---------------------------------------------------------------- 主流程

def main():
    login_only = "--login" in sys.argv
    status_only = "--status" in sys.argv
    restore_state_file()

    # ---- 第一步：API 免浏览器前置判断 ----
    js = api_status()
    if js:
        d = describe(js)
        log(f"API 状态: state={d['state']} 在线至={d['expires']} 剩{d['days_left']}天 "
            f"可签到={d['can_renew']} 下次={d['next']}")
        if status_only:
            print(json.dumps(js, ensure_ascii=False, indent=1))
            sys.exit(0)
        if not login_only and not d["can_renew"]:
            log("未到签到时间（API 判断），无需启动浏览器")
            notify("🕐 Enzonic 未到签到时间", [
                f"<b>服务器</b>　{SERVER_ID}",
                f"<b>在线至</b>　{d['expires']}（剩 {d['days_left']} 天）",
                f"<b>下次签到</b>　{d['next']}",
                f"<b>冷却</b>　　{d['cooldown_hours']} 小时 / 每次加 {d['renew_days']} 天",
            ])
            sys.exit(0)
    elif status_only:
        log("未配置 ENZ_API_KEY 或 API 不可用")
        sys.exit(1)

    # ---- 第二步：浏览器会话签到 ----
    if not os.path.exists(STATE_PATH) and not login_only:
        log(f"没有会话文件 {STATE_PATH}，尝试账号密码登录")

    with sync_playwright() as p:
        browser = None
        mailbox = None
        try:
            browser = launch(p)
            kwargs = {"viewport": {"width": 1440, "height": 900},
                      "locale": "zh-CN", "timezone_id": "Asia/Shanghai"}
            if os.path.exists(STATE_PATH):
                kwargs["storage_state"] = STATE_PATH
                log(f"载入会话: {STATE_PATH}")
            ctx = browser.new_context(**kwargs)
            page = ctx.new_page()
            page.set_default_timeout(30000)

            if MAIL_TOKEN:
                mailbox = MailBox(browser)
                log("临时邮箱已接入，验证码可自动获取")
            elif not OTP_ENV:
                log("未配置 ENZ_MAIL_TOKEN，登录若需验证码将转人工输入")

            page.goto(BOT_URL, wait_until="domcontentloaded", timeout=60000)
            time.sleep(8)

            if _signed_out(page):
                log("会话已失效，需要重新登录")
                if not login(page, ctx, mailbox):
                    notify("❌ Enzonic 签到失败",
                           ["<b>原因</b>　登录失败（会话失效且无法自动登录）",
                            f"<b>服务器</b>　{SERVER_ID}"])
                    sys.exit(1)
                page.goto(BOT_URL, wait_until="domcontentloaded", timeout=60000)
                time.sleep(10)
                if _signed_out(page):
                    log("登录后仍进不去服务器页")
                    sys.exit(1)

            if login_only:
                log("--login 模式：会话已保存，退出")
                sys.exit(0)

            try:
                name = page.title().split("·")[0].strip()
            except Exception:
                name = SERVER_ID
            log(f"服务器: {name}")

            result, st = do_renew(page)
            try:
                ctx.storage_state(path=STATE_PATH)
            except Exception:
                pass

            if result is True:
                notify("✅ Enzonic 签到成功", [
                    f"<b>服务器</b>　{name}",
                    f"<b>在线至</b>　{st.get('old_until') or '?'} → <b>{st['until'] or '?'}</b>",
                    f"<b>剩余</b>　　{st['left'] or '?'}",
                ])
                sys.exit(0)
            if result == "SKIP":
                log("未到签到时间，跳过")
                # 每 6 小时跑一次，跳过状态每天会有两次，不发 Telegram 免得刷屏
                sys.exit(0)

            notify("❌ Enzonic 签到失败", [
                f"<b>服务器</b>　{name}",
                f"<b>在线至</b>　{st['until'] or '?'}",
                f"<b>提示</b>　　{st['hint'][:80]}",
            ])
            sys.exit(1)
        except Exception as e:
            log(f"运行异常: {e}")
            notify("❌ Enzonic 签到异常", [f"<b>错误</b>　{str(e)[:200]}"])
            sys.exit(1)
        finally:
            if mailbox:
                mailbox.close()
            if browser:
                try:
                    browser.close()
                except Exception:
                    pass


if __name__ == "__main__":
    main()
