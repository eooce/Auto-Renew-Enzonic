#!/usr/bin/env python3
# -*- coding: utf-8 -*-

from __future__ import annotations
import os
import re
import sys
import json
import httpx
import socket
import logging
import argparse
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

# 从环境变量获取账号密码和 TG 配置
EMAIL        = os.environ.get("EMAIL") or ""        # 登录邮箱
API_KEY      = os.environ.get("API_KEY") or ""      # 登录密钥必填
TG_CHAT_ID   = os.environ.get("TG_CHAT_ID") or ""   # tg通知 chat id(可选)
TG_BOT_TOKEN = os.environ.get("TG_BOT_TOKEN") or "" # tg通知bot token(可选)
NOTIFY_TITLE = "🇺🇸 Enzonic 保活通知"                 # TG通知标题

PANEL_URL = "https://panel.enzonic.com"
API_BASE = PANEL_URL + "/api/client"
USER_AGENT = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
API_KEY_RE = re.compile(r"^hydro_[A-Za-z0-9]{8,}$")
TELEGRAM_API_BASE = "https://api.telegram.org"
BASE_DIR = Path(__file__).resolve().parent
log = logging.getLogger("keep_awake")

NOTIFY_TZ = timezone(timedelta(hours=8)) 
PROXY_ENV_VARS = ("PROXY_SERVER", "PROXY", "HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy")

EXIT_OK, EXIT_FAIL, EXIT_LOGIN, EXIT_NO_SERVER = 0, 1, 2, 3
STATUS_ICON = {EXIT_OK: "✅", EXIT_LOGIN: "🔑", EXIT_NO_SERVER: "⚠️", EXIT_FAIL: "❌", 130: "✋"}
STATUS_TEXT = {EXIT_OK: "成功", EXIT_LOGIN: "需要登录", EXIT_NO_SERVER: "未找到服务器", EXIT_FAIL: "失败", 130: "已中断"}

# ---- 以下常量只在浏览器模式用到 ----
# 页面结构取自面板前端源码：article[data-testid="server-card"]、.hero-acts、div.toast；文案同时兼容中英文
SERVER_CARD = 'article[data-testid="server-card"]'
KEEP_AWAKE_TEXT = re.compile(r"保持唤醒|Keep awake", re.I)
TOAST = "div.toast"
TOAST_OK_TITLE = re.compile(r"已保持唤醒|Kept awake", re.I)
# 面板偶尔弹出「新品推荐」之类的模态框挡住按钮；只认这些明确的“关闭类”文案（“跳过”可能是在付费按钮，不能点）
POPUP_DISMISS_TEXT = re.compile(r"^\s*(暂不|稍后|关闭|知道了|Not now|Later|Dismiss|Close|Got it)\s*$", re.I)

# 把密钥写进面板的 localStorage（键名 enz-api-key，前端启动时优先读它，等同在登录页点「改用 API 密钥」粘贴密钥）
INSTALL_API_KEY = """
(apiKey) => {
  if (location.origin !== "https://panel.enzonic.com") return;
  try { localStorage.setItem("enz-api-key", apiKey); } catch (e) {}
}
"""

# 带着密钥在面板页面里请求账号接口确认密钥有效。
# 不跟随跳转：密钥无效时服务端会 302 到登录页，跟随的话拿到的就是 200 的 HTML，会被误判成成功
KEY_CHECK = """
async (key) => {
  const ctrl = new AbortController();
  const timer = setTimeout(() => ctrl.abort(), 15000);
  try {
    const r = await fetch("/api/client/account", { cache: "no-store", redirect: "manual", headers: { Authorization: "Bearer " + key }, signal: ctrl.signal });
    let email = "", username = "", ok = false;
    try { const j = await r.json(); const a = j.attributes || {}; ok = !!j.attributes; email = a.email || ""; username = a.username || ""; } catch (e) {}
    return { status: r.status, ok, email, username };
  } catch (e) {
    return { error: String((e && e.message) || e) };
  } finally {
    clearTimeout(timer);
  }
}
"""

# 点击前注入：用 MutationObserver 记录每一个出现过的提示框，避免它 3 秒后自动消失导致漏读
TOAST_OBSERVER = """
() => {
  window.__toasts = [];
  const seen = new Set();
  const grab = (el) => {
    if (!el.matches || !el.matches("div.toast") || seen.has(el)) return;
    seen.add(el);
    const t = (sel) => (el.querySelector(sel)?.textContent || "").trim();
    window.__toasts.push({ kind: el.getAttribute("data-kind") || "", title: t(".tx b"), text: t(".tx span") });
  };
  new MutationObserver((muts) => {
    for (const m of muts) {
      for (const n of m.addedNodes) {
        if (n.nodeType !== 1) continue;
        grab(n);
        n.querySelectorAll?.("div.toast").forEach(grab);
      }
    }
  }).observe(document.body, { childList: true, subtree: true });
}
"""

# 浏览器模式才需要 playwright，按需导入；接口模式不依赖它
sync_playwright = None
PlaywrightError = PlaywrightTimeout = RuntimeError


class ScriptError(Exception):
    """带退出码的业务错误。"""

    def __init__(self, code: int, message: str):
        super().__init__(message)
        self.code = code


class CloudflareBlocked(ScriptError):
    """接口被 Cloudflare 拦截（返回了网页而不是接口数据），应退回浏览器模式。"""

    def __init__(self, message: str):
        super().__init__(EXIT_FAIL, message)


def first_line(error: BaseException) -> str:
    text = str(error).strip()
    return text.splitlines()[0] if text else error.__class__.__name__


def parse_args() -> argparse.Namespace:
    ap = argparse.ArgumentParser(description="Enzonic 面板「保持唤醒」自动保活")
    ap.add_argument("--server-id", help="只续期这一台：服务器短 id 或 uuid（默认账号下全部）")
    ap.add_argument("--server-name", help="只续期名称包含这段文字的那一台（不区分大小写）")
    ap.add_argument("--browser", action="store_true", help="强制走浏览器模式（默认走接口）")
    ap.add_argument("--headless", action="store_true", help="（浏览器模式）不显示浏览器窗口")
    ap.add_argument("--channel", default="chrome",
                    help='（浏览器模式）使用本机已装的浏览器（默认 chrome，启动失败会自动改用自带 Chromium）；传 "" 则直接用自带 Chromium')
    ap.add_argument("--proxy", help="代理，如 socks5://127.0.0.1:1080；不填则读环境变量")
    ap.add_argument("--no-proxy", action="store_true", help="忽略环境变量里的代理设置，直连")
    ap.add_argument("--timeout", type=int, default=30, help="单个请求/页面操作的超时秒数（默认 30）")
    ap.add_argument("--profile-dir", default="profile", help="（浏览器模式）浏览器数据目录（默认 ./profile）")
    ap.add_argument("--dry-run", action="store_true", help="只登录、取服务器，不续期")
    ap.add_argument("--verbose", action="store_true", help="输出调试日志")
    return ap.parse_args()


def resolve_proxy(args: argparse.Namespace) -> str | None:
    """--proxy > 环境变量（sing-box 代理脚本会写入 PROXY_SERVER=socks5://127.0.0.1:1080）。"""
    if args.no_proxy:
        return None
    value = args.proxy or ""
    if not value:
        for name in PROXY_ENV_VARS:
            value = os.environ.get(name, "").strip()
            if value:
                break
    if not value:
        return None
    return value if "://" in value else f"http://{value}"


def describe(servers: list[dict]) -> str:
    parts = []
    for s in servers:
        parts.append(f"[{s['id']}] {s['name'] or '(未命名)'}" + (f"（{s['state']}）" if s["state"] else ""))
    return "、".join(parts)


def pick_server(servers: list[dict], server_id: str | None, name_filter: str | None) -> dict:
    """按 --server-id（短 id / uuid / uuid 前缀）或 --server-name（名称包含）挑出唯一一台。"""
    if server_id:
        servers = [s for s in servers if s["id"] == server_id or s["uuid"] == server_id or s["uuid"].startswith(server_id)]
        if not servers:
            raise ScriptError(EXIT_NO_SERVER, f"没有 ID 为「{server_id}」的服务器。")
    elif name_filter:
        key = name_filter.lower()
        servers = [s for s in servers if key in s["name"].lower()]
        if not servers:
            raise ScriptError(EXIT_NO_SERVER, f"没有名称包含「{name_filter}」的服务器。")
    if len(servers) != 1:
        raise ScriptError(EXIT_NO_SERVER, f"有多台服务器匹配，请用 --server-id 指定其中一台：{describe(servers)}")
    return servers[0]


# ---------- 接口模式 ----------

def api_call(client: "httpx.Client", method: str, path: str, json_body: dict | None = None) -> tuple[int, str, object]:
    try:
        resp = client.request(method, path, json=json_body)
    except httpx.HTTPError as e:
        raise ScriptError(EXIT_FAIL, f"连不上面板接口 {path}：{first_line(e)}（如配置了代理，请检查代理是否可用）")
    if resp.status_code in (403, 429, 503) and "text/html" in resp.headers.get("content-type", ""):
        raise CloudflareBlocked(f"面板接口返回了 HTTP {resp.status_code} 的网页而不是数据（像是 Cloudflare 拦截）")
    try:
        return resp.status_code, resp.text, resp.json()
    except ValueError:
        return resp.status_code, resp.text, None


def api_error_text(status: int, text: str, data: object) -> str:
    """把面板接口的错误响应整理成一句话。"""
    if isinstance(data, dict):
        err = data.get("error")
        if isinstance(err, dict):
            return str(err.get("message") or err.get("code") or err)
        if isinstance(err, str):
            return err
        errors = data.get("errors")
        if isinstance(errors, list) and errors and isinstance(errors[0], dict):
            return str(errors[0].get("detail") or errors[0].get("title") or errors[0])
        if isinstance(data.get("message"), str):
            return data["message"]
    return (text or "").strip()[:200]


def fetch_servers(client: "httpx.Client") -> list[dict]:
    servers, page = [], 1
    while True:
        _, _, data = api_call(client, "GET", f"{API_BASE}?per_page=100&page={page}")
        data = data if isinstance(data, dict) else {}
        for item in data.get("data", []):
            attrs = item.get("attributes") or {}
            servers.append({
                "id": attrs.get("identifier") or "",
                "uuid": attrs.get("uuid") or "",
                "name": attrs.get("name") or "",
                "state": attrs.get("status") or "",
            })
        pages = ((data.get("meta") or {}).get("pagination") or {}).get("total_pages") or 1
        if page >= pages or page >= 10:
            return servers
        page += 1


def run_http(args: argparse.Namespace, outcome: dict, proxy: str | None) -> int:
    if httpx is None:
        raise ScriptError(EXIT_FAIL, "接口模式需要 httpx：请先执行 pip install -r requirements.txt")
    if not API_KEY_RE.match(API_KEY):
        raise ScriptError(EXIT_LOGIN, "API_KEY 格式不对：面板 API 密钥以 hydro_ 开头，后面是字母数字。")
    options = {"timeout": args.timeout, "follow_redirects": True,
               "headers": {"Authorization": f"Bearer {API_KEY}", "Accept": "application/json", "User-Agent": USER_AGENT,
                           "Origin": PANEL_URL, "Referer": PANEL_URL + "/"}}
    if proxy:
        log.info("接口请求使用代理：%s", proxy)
        options["proxy"] = proxy
    try:
        client = httpx.Client(**options)
    except Exception as e:  # 代理地址不合法，或 SOCKS 代理但没装 socksio
        raise ScriptError(EXIT_FAIL, f"代理设置无效（{proxy}）：{first_line(e)}。SOCKS 代理需要安装 httpx[socks]")

    with client:  # 登录、取服务器、续期都走同一个 session
        # 1) 登录：带密钥请求账号接口
        status, text, data = api_call(client, "GET", f"{API_BASE}/account")
        if status in (401, 403):
            raise ScriptError(EXIT_LOGIN, f"API 密钥无效或已被撤销（HTTP {status} {api_error_text(status, text, data)}），请更新 API_KEY。")
        if status >= 400:
            raise ScriptError(EXIT_FAIL, f"账号接口返回 HTTP {status}：{api_error_text(status, text, data)}")
        attrs = (data.get("attributes") if isinstance(data, dict) else None) or {}
        outcome["account"] = attrs.get("email") or attrs.get("username") or ""
        outcome["login_at"] = datetime.now(NOTIFY_TZ)
        log.info("API 密钥登录成功，账号：%s", mask_email(outcome["account"]) or "(未知)")

        # 2) 获取服务器 id：默认取账号下全部，可用 --server-id / --server-name 只选一台
        servers = fetch_servers(client)
        if not servers:
            raise ScriptError(EXIT_NO_SERVER, "账号下没有服务器。")
        if args.server_id or args.server_name:
            servers = [pick_server(servers, args.server_id, args.server_name)]
        log.info("服务器列表：%s", describe(servers))
        outcome["servers"] = servers
        if args.dry_run:
            log.info("[dry-run] 已登录并获取服务器，不调用续期接口。")
            outcome["detail"] = "[dry-run] 已登录并获取服务器，未续期"
            outcome["dry_run"] = True
            return EXIT_OK

        # 3) 保持唤醒：就是「保持唤醒」按钮背后调的接口，逐台调用
        failures = []
        for server in servers:
            status, text, data = api_call(client, "POST", f"{API_BASE}/billing/servers/{server['uuid']}/touch", {})
            if 200 <= status < 300:
                server["touched"] = (data.get("last_activity_at") if isinstance(data, dict) else None) or ""
                log.info("续期成功：服务器 %s（last_activity_at %s）", server["id"], server["touched"] or "未知")
            else:
                failures.append(f"服务器 {server['id']}：HTTP {status} {api_error_text(status, text, data)}")
        if failures:
            raise ScriptError(EXIT_FAIL, "续期失败：" + "；".join(failures))
        return EXIT_OK


# ---------- 浏览器模式（仅作接口被拦截时的退路） ----------

def import_playwright() -> None:
    global sync_playwright, PlaywrightError, PlaywrightTimeout
    if sync_playwright is not None:
        return
    try:
        from playwright.sync_api import Error as pw_error
        from playwright.sync_api import TimeoutError as pw_timeout
        from playwright.sync_api import sync_playwright as pw_sync
    except ImportError:
        raise ScriptError(EXIT_FAIL, "浏览器模式需要 playwright：pip install -r requirements-browser.txt && python -m playwright install chromium")
    sync_playwright, PlaywrightError, PlaywrightTimeout = pw_sync, pw_error, pw_timeout


def looks_like_sign_in(page) -> bool:
    if re.search(r"/sign-(in|up)", page.url):
        return True
    try:
        return page.locator(".cl-rootBox, .cl-signIn-root, .cl-signUp-root").count() > 0
    except PlaywrightError:
        return False


def goto(page, url: str, args: argparse.Namespace) -> None:
    for attempt in range(1, 4):
        try:
            page.goto(url, wait_until="domcontentloaded", timeout=args.timeout * 1000)
            if looks_like_sign_in(page):
                raise ScriptError(EXIT_LOGIN, "页面跳到了登录页：API 密钥无效或已被撤销，请更新 API_KEY。")
            return
        except PlaywrightTimeout:
            if attempt < 3:
                log.warning("打开 %s 超时，第 %d 次重试…", url, attempt)
        except PlaywrightError as e:
            # 典型的是代理连不上（ERR_PROXY_CONNECTION_FAILED）或域名解析失败，重试也没用
            raise ScriptError(EXIT_FAIL, f"打开 {url} 失败：{first_line(e)}（如配置了代理，请检查代理是否可用）")
    raise ScriptError(EXIT_FAIL, f"无法打开 {url}（连续 3 次超时，如配置了代理，请检查代理是否可用）")


def ensure_logged_in(page, args: argparse.Namespace, outcome: dict) -> None:
    goto(page, PANEL_URL, args)
    try:
        result = page.evaluate(KEY_CHECK, API_KEY)
    except PlaywrightError as e:
        result = {"error": first_line(e)}
    if result.get("error"):
        raise ScriptError(EXIT_FAIL, f"连不上面板接口：{result['error']}（如配置了代理，请检查代理是否可用）")
    status = int(result.get("status") or 0)
    if status in (401, 403, 0):
        raise ScriptError(EXIT_LOGIN, f"API 密钥无效或已被撤销（{f'HTTP {status}' if status else '接口跳转到了登录页'}），请更新 API_KEY。")
    if status != 200 or not result.get("ok"):
        raise ScriptError(EXIT_FAIL, f"账号接口返回 HTTP {status}，没能确认密钥是否有效。")
    outcome["account"] = result.get("email") or result.get("username") or ""
    outcome["login_at"] = datetime.now(NOTIFY_TZ)
    log.info("API 密钥登录成功，账号：%s", mask_email(outcome["account"]) or "(未知)")


def list_servers(page) -> list[dict]:
    cards = page.locator(SERVER_CARD)
    servers = []
    for i in range(cards.count()):
        card = cards.nth(i)
        server_id = card.get_attribute("data-id") or ""
        servers.append({
            "id": server_id,
            "uuid": "",
            "name": (card.get_attribute("aria-label") or "").strip(),
            "state": card.get_attribute("data-state") or "",
            "href": f"/s/{server_id}" if server_id else "",
        })
    return servers


def wait_for_cards(page, args: argparse.Namespace) -> list[dict]:
    """等待服务器列表渲染完成（卡片数量连续两次轮询不变）。"""
    for attempt in range(2):
        if attempt:
            log.info("列表还没出现，刷新页面再试…")
            page.reload(wait_until="domcontentloaded")
        deadline = time.time() + args.timeout
        last, same = -1, 0
        while time.time() < deadline:
            count = page.locator(SERVER_CARD).count()
            same = same + 1 if (count == last and count > 0) else 0
            last = count
            if same >= 1:
                return list_servers(page)
            page.wait_for_timeout(500)
    return []


def dismiss_popups(page) -> None:
    """把「新品推荐」之类挡路的模态框点掉；没有就什么都不做。"""
    try:
        button = page.get_by_role("button", name=POPUP_DISMISS_TEXT).first
        if button.is_visible():
            button.click(timeout=3000)
            log.info("已关闭挡路的弹窗（%s）", button.inner_text().strip())
            page.wait_for_timeout(300)
    except PlaywrightError:
        pass


def open_server(page, server: dict, args: argparse.Namespace) -> None:
    goto(page, PANEL_URL + server["href"], args)
    pattern = re.compile(r"/s/" + re.escape(server["id"]) + r"(?:[/?#]|$)")
    try:
        page.wait_for_url(pattern, timeout=args.timeout * 1000)
    except PlaywrightTimeout:
        raise ScriptError(EXIT_NO_SERVER, f"没能进入服务器页面 {server['href']}（ID 可能不对，或没有权限）。")
    try:
        page.wait_for_selector(".hero-acts", state="visible", timeout=args.timeout * 1000)
    except PlaywrightTimeout:
        log.info("页面上的操作区还没渲染出来，继续尝试找按钮…")
    dismiss_popups(page)


def page_summary(page) -> str:
    """出错时描述页面现状：地址、状态文字、操作区里有哪些按钮。"""
    parts = [f"当前地址 {page.url}"]
    for sel in ("h1", "p.lead"):
        try:
            if page.locator(sel).count():
                parts.append(f"{sel}={page.locator(sel).first.inner_text(timeout=1000).strip()[:60]!r}")
        except PlaywrightError:
            pass
    try:
        buttons = page.locator(".hero-acts button")
        if buttons.count():
            parts.append("按钮=" + "/".join(t.strip() for t in buttons.all_inner_texts() if t.strip()))
    except PlaywrightError:
        pass
    return "，".join(parts)


def read_toasts(page) -> list[dict]:
    try:
        recorded = page.evaluate("window.__toasts || []")
        if recorded:
            return recorded
        toasts = []
        for t in page.locator(TOAST).all():
            toasts.append({
                "kind": t.get_attribute("data-kind") or "",
                "title": t.locator(".tx b").first.inner_text().strip() if t.locator(".tx b").count() else "",
                "text": t.locator(".tx span").first.inner_text().strip() if t.locator(".tx span").count() else "",
            })
        return toasts
    except PlaywrightError:
        return []


def wait_for_toasts(page, timeout_s: int) -> list[dict]:
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        if read_toasts(page):
            page.wait_for_timeout(600)  # 再等一下，防止后面还跟着一条错误提示
            return read_toasts(page)
        page.wait_for_timeout(250)
    return []


def keep_awake(page, args: argparse.Namespace) -> str:
    """点击「保持唤醒」，确认提示框；返回提示框里的文字。"""
    btn = page.locator(".hero-acts").get_by_role("button", name=KEEP_AWAKE_TEXT).first
    try:
        btn.wait_for(state="visible", timeout=args.timeout * 1000)
    except PlaywrightTimeout:
        raise ScriptError(
            EXIT_FAIL,
            "没找到「保持唤醒」按钮：服务器可能不在线（休眠/已停止/启动中），或不是免费/Flex 服务器。" + page_summary(page),
        )

    page.evaluate(TOAST_OBSERVER)
    try:
        btn.click(timeout=args.timeout * 1000)
    except PlaywrightTimeout:
        dismiss_popups(page)  # 弹窗可能在页面加载后才出现，点不到就再清一次重试
        btn.click(timeout=args.timeout * 1000)
    log.info("已点击「保持唤醒」，等待提示框…")

    toasts = wait_for_toasts(page, args.timeout)
    if not toasts:
        raise ScriptError(EXIT_FAIL, f"点击后 {args.timeout} 秒内没有出现提示框。" + page_summary(page))
    errors = [t for t in toasts if t["kind"] == "error"]
    if errors:
        raise ScriptError(EXIT_FAIL, "续期失败：" + "；".join(f"{t['title']} {t['text']}".strip() for t in errors))
    ok = [t for t in toasts if TOAST_OK_TITLE.search(t["title"])]
    if not ok:
        raise ScriptError(EXIT_FAIL, "出现了无法识别的提示框：" + json.dumps(toasts, ensure_ascii=False))
    summary = f"{ok[0]['title']} {ok[0]['text']}".strip()
    log.info("续期成功：%s", summary)

    # 提示框约 3 秒后自动消失；这里只是确认一下，不消失也不算失败
    try:
        page.locator(TOAST).first.wait_for(state="hidden", timeout=8000)
        log.info("提示框已自动消失。")
    except PlaywrightTimeout:
        log.warning("提示框 8 秒后仍未消失，不影响结果。")
    return summary


def launch_browser(p, args: argparse.Namespace, profile_dir: Path, proxy: str | None):
    options = {
        "user_data_dir": str(profile_dir),
        "headless": args.headless,
        "locale": "zh-CN",
        "viewport": {"width": 1440, "height": 900},
        "args": ["--disable-blink-features=AutomationControlled"],
    }
    if proxy:
        options["proxy"] = {"server": proxy}
        log.info("浏览器使用代理：%s", proxy)
    if not args.channel:
        return p.chromium.launch_persistent_context(**options)
    try:
        return p.chromium.launch_persistent_context(channel=args.channel, **options)
    except PlaywrightError as e:
        msg = str(e)
        if "already in use" in msg or "ProcessSingleton" in msg:
            raise
        log.warning("无法用 %s 启动（%s），改用 Playwright 自带的 Chromium…", args.channel, first_line(e))
        return p.chromium.launch_persistent_context(**options)


def save_debug(page, tag: str) -> Path | None:
    out_dir = BASE_DIR / "screenshots"
    try:
        out_dir.mkdir(parents=True, exist_ok=True)
        page.wait_for_timeout(1500)  # 给页面一点渲染时间，否则截图可能是一片黑
        path = out_dir / f"{tag}-{datetime.now():%Y%m%d-%H%M%S}.png"
        page.screenshot(path=str(path))
        log.info("已保存截图：%s", path)
        return path
    except PlaywrightError as e:
        log.warning("截图失败：%s", first_line(e))
        return None


def run_browser(args: argparse.Namespace, outcome: dict, proxy: str | None) -> int:
    import_playwright()
    profile_dir = Path(args.profile_dir)
    if not profile_dir.is_absolute():
        profile_dir = BASE_DIR / profile_dir
    profile_dir.mkdir(parents=True, exist_ok=True)

    with sync_playwright() as p:
        try:
            ctx = launch_browser(p, args, profile_dir, proxy)
        except PlaywrightError as e:
            msg = str(e)
            outcome["detail"] = "浏览器启动失败：" + first_line(e)
            log.error("%s", outcome["detail"])
            if "already in use" in msg or "ProcessSingleton" in msg:
                log.error("profile 目录正被另一个浏览器进程占用：请关掉上次残留的窗口，或等上一次运行结束。")
            elif "Executable doesn't exist" in msg:
                log.error("请先执行：python -m playwright install chromium（或安装 Chrome 后去掉 --channel \"\"）")
            else:
                log.error("请安装 Chrome，或先执行：python -m playwright install chromium")
            return EXIT_FAIL

        ctx.set_default_timeout(args.timeout * 1000)
        # 密钥写进 localStorage，页面一加载就是已登录状态
        ctx.add_init_script(f"({INSTALL_API_KEY})({json.dumps(API_KEY)});")
        page = ctx.pages[0] if ctx.pages else ctx.new_page()

        def run() -> None:
            ensure_logged_in(page, args, outcome)
            if args.server_id:
                server = {"id": args.server_id, "uuid": "", "name": "", "state": "", "href": f"/s/{args.server_id}"}
            else:
                servers = wait_for_cards(page, args)
                if not servers:
                    raise ScriptError(EXIT_NO_SERVER, "账号下没有服务器，或者列表没能加载出来（见截图）。")
                server = pick_server(servers, None, args.server_name)
            log.info("目标服务器：%s", describe([server]))
            outcome["servers"] = [server]
            open_server(page, server, args)
            if args.dry_run:
                log.info("[dry-run] 已进入服务器页面，不点击按钮。%s", page_summary(page))
                outcome["detail"] = "[dry-run] 已进入服务器页面，未点击按钮"
                outcome["dry_run"] = True
                return
            outcome["detail"] = keep_awake(page, args)

        try:
            run()
            return EXIT_OK
        except ScriptError as e:
            log.error("%s", e)
            outcome["detail"] = str(e)
            outcome["screenshot"] = save_debug(page, "fail")
            return e.code
        except KeyboardInterrupt:
            log.warning("已中断。")
            outcome["detail"] = "被用户中断"
            return 130
        except (PlaywrightTimeout, PlaywrightError) as e:
            outcome["detail"] = "浏览器操作出错：" + first_line(e)
            log.error("%s", outcome["detail"])
            outcome["screenshot"] = save_debug(page, "error")
            return EXIT_FAIL
        finally:
            ctx.close()


# ---------- Telegram 通知 ----------

def mask_email(account: str) -> str:
    """wx****ux@gmail.com：本地部分只留头尾各 2 位。"""
    local, sep, domain = account.partition("@")
    if len(local) > 4:
        local = local[:2] + "****" + local[-2:]
    elif local:
        local = local[:1] + "****"
    return local + sep + domain


def format_login_time(moment: datetime) -> str:
    return f"{moment.year}-{moment.month}-{moment.day} {moment:%H:%M:%S}"  # 2027-1-1 20:35:25


def join_lines(*lines: str | None) -> str:
    """拼通知正文：None 表示这一行不显示，空字符串是真正的空行。"""
    return "\n".join(line for line in lines if line is not None)


def multipart_encode(fields: dict[str, str], file_name: str, file_bytes: bytes) -> tuple[bytes, str]:
    boundary = "----enzonic" + uuid.uuid4().hex
    buf = io.BytesIO()
    for name, value in fields.items():
        buf.write(f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'.encode("utf-8"))
    buf.write(f'--{boundary}\r\nContent-Disposition: form-data; name="photo"; filename="{file_name}"\r\n'
              f"Content-Type: image/png\r\n\r\n".encode("utf-8"))
    buf.write(file_bytes)
    buf.write(f"\r\n--{boundary}--\r\n".encode("utf-8"))
    return buf.getvalue(), f"multipart/form-data; boundary={boundary}"


def telegram_request(token: str, method: str, data: bytes, content_type: str) -> None:
    req = urllib.request.Request(f"{TELEGRAM_API_BASE}/bot{token}/{method}", data=data,
                                 headers={"Content-Type": content_type})
    with urllib.request.urlopen(req, timeout=20) as resp:
        payload = json.loads(resp.read().decode("utf-8"))
    if not payload.get("ok"):
        raise RuntimeError(f"Telegram 返回错误：{payload.get('description')}")


def telegram_send(token: str, chat_id: str, text: str, photo: Path | None) -> None:
    if photo and photo.exists():
        body, content_type = multipart_encode({"chat_id": chat_id, "caption": text[:1024]}, photo.name, photo.read_bytes())
        telegram_request(token, "sendPhoto", body, content_type)
    else:
        body = urllib.parse.urlencode({"chat_id": chat_id, "text": text[:4096], "disable_web_page_preview": "true"}).encode("utf-8")
        telegram_request(token, "sendMessage", body, "application/x-www-form-urlencoded")


def notify(outcome: dict) -> None:
    """TG_BOT_TOKEN 和 TG_CHAT_ID 都配置了才发，发不出去不影响退出码。
    续期成功时每台服务器发一条；其余情况（失败、需要登录、dry-run）发一条说明。"""
    if not (TG_BOT_TOKEN and TG_CHAT_ID):
        log.debug("未配置 TG_BOT_TOKEN / TG_CHAT_ID，跳过通知")
        return
    account = EMAIL or outcome.get("account", "")
    account_line = f"👤 登录账户: {mask_email(account)}" if account else None
    time_line = f"⏱️ 登录时间: {format_login_time(outcome['login_at'])}" if outcome.get("login_at") else None
    code = outcome["code"]
    servers = outcome.get("servers") or []

    if code == EXIT_OK and not outcome.get("dry_run") and servers:
        messages = [join_lines(NOTIFY_TITLE, "", f"✅ 服务器 {s['id']} 续期成功", account_line, time_line)
                    for s in servers]
    else:
        icon = "🧪" if outcome.get("dry_run") else STATUS_ICON.get(code, "❌")
        server_line = "、".join(s["id"] for s in servers)
        if os.environ.get("GITHUB_RUN_ID"):
            source = ("运行记录：" + f"{os.environ.get('GITHUB_SERVER_URL', '')}/{os.environ.get('GITHUB_REPOSITORY', '')}"
                      f"/actions/runs/{os.environ['GITHUB_RUN_ID']}")
        else:
            source = f"{datetime.now().astimezone().strftime('%Y-%m-%d %H:%M %Z')} · {socket.gethostname()}"
        messages = [join_lines(f"{icon} {NOTIFY_TITLE}", "", outcome.get("detail") or STATUS_TEXT.get(code, ""),
                               f"服务器：{server_line}" if server_line else None, account_line, time_line, source)]
    photo = outcome["screenshot"] if code != EXIT_OK else None
    for index, text in enumerate(messages):
        try:
            telegram_send(TG_BOT_TOKEN, TG_CHAT_ID, text[:4096], photo if index == 0 else None)
        except Exception as e:  # 通知失败不能影响主流程的退出码
            log.warning("Telegram 通知发送失败：%s", e)
            return
    log.info("Telegram 通知已发送（%d 条）。", len(messages))


# ---------- 入口 ----------

def execute(args: argparse.Namespace, outcome: dict, proxy: str | None) -> int:
    if not args.browser:
        try:
            return run_http(args, outcome, proxy)
        except CloudflareBlocked as e:
            log.warning("%s，改用浏览器模式重试…", e)
    return run_browser(args, outcome, proxy)


def main() -> int:
    args = parse_args()
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)-7s %(message)s",
        datefmt="%H:%M:%S",
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)  # 不打印 httpx 自己的每条请求日志
    outcome = {"code": EXIT_FAIL, "account": "", "login_at": None, "servers": [], "detail": "", "screenshot": None}
    try:
        if not API_KEY:
            raise ScriptError(EXIT_LOGIN, "未配置环境变量 API_KEY（面板 API 密钥，hydro_ 开头）。")
        code = execute(args, outcome, resolve_proxy(args))
    except KeyboardInterrupt:
        log.warning("已中断。")
        outcome["detail"] = "被用户中断"
        code = 130
    except ScriptError as e:
        log.error("%s", e)
        outcome["detail"] = str(e)
        code = e.code
    outcome["code"] = code
    notify(outcome)
    return code


if __name__ == "__main__":
    sys.exit(main())
