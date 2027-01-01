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
log = logging.getLogger("keep_awake")

NOTIFY_TZ = timezone(timedelta(hours=8))
PROXY_ENV_VARS = ("PROXY_SERVER", "PROXY", "HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy")

EXIT_OK, EXIT_FAIL, EXIT_LOGIN, EXIT_NO_SERVER = 0, 1, 2, 3
STATUS_ICON = {EXIT_OK: "✅", EXIT_LOGIN: "🔑", EXIT_NO_SERVER: "⚠️", EXIT_FAIL: "❌", 130: "✋"}
STATUS_TEXT = {EXIT_OK: "成功", EXIT_LOGIN: "需要登录", EXIT_NO_SERVER: "未找到服务器", EXIT_FAIL: "失败", 130: "已中断"}


class ScriptError(Exception):
    """带退出码的业务错误。"""

    def __init__(self, code: int, message: str):
        super().__init__(message)
        self.code = code


def first_line(error: BaseException) -> str:
    text = str(error).strip()
    return text.splitlines()[0] if text else error.__class__.__name__


def parse_args() -> argparse.Namespace:
    ap = argparse.ArgumentParser(description="Enzonic 面板「保持唤醒」自动保活")
    ap.add_argument("--server-id", help="只续期这一台：服务器短 id 或 uuid（默认账号下全部）")
    ap.add_argument("--server-name", help="只续期名称包含这段文字的那一台（不区分大小写）")
    ap.add_argument("--proxy", help="代理，如 socks5://127.0.0.1:1080；不填则读环境变量")
    ap.add_argument("--no-proxy", action="store_true", help="忽略环境变量里的代理设置，直连")
    ap.add_argument("--timeout", type=int, default=30, help="单个请求的超时秒数（默认 30）")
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
        parts.append(f"[{s['id']}] {s['name'] or '(未命名)'}")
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


# ---------- 接口 ----------

def api_call(client: httpx.Client, method: str, path: str, json_body: dict | None = None) -> tuple[int, str, object]:
    try:
        resp = client.request(method, path, json=json_body)
    except httpx.HTTPError as e:
        raise ScriptError(EXIT_FAIL, f"连不上面板接口 {path}：{first_line(e)}（如配置了代理，请检查代理是否可用）")
    if resp.status_code in (403, 429, 503) and "text/html" in resp.headers.get("content-type", ""):
        raise ScriptError(EXIT_FAIL, f"面板接口返回了 HTTP {resp.status_code} 的网页而不是数据（像是 Cloudflare 拦截），换个网络/代理再试")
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


def fetch_servers(client: httpx.Client) -> list[dict]:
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
            })
        pages = ((data.get("meta") or {}).get("pagination") or {}).get("total_pages") or 1
        if page >= pages or page >= 10:
            return servers
        page += 1


def run(args: argparse.Namespace, outcome: dict, proxy: str | None) -> int:
    if httpx is None:
        raise ScriptError(EXIT_FAIL, "缺少 httpx：请先执行 pip install -r requirements.txt")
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
                touched = (data.get("last_activity_at") if isinstance(data, dict) else None) or "未知"
                log.info("续期成功：服务器 %s（last_activity_at %s）", server["id"], touched)
            else:
                failures.append(f"服务器 {server['id']}：HTTP {status} {api_error_text(status, text, data)}")
        if failures:
            raise ScriptError(EXIT_FAIL, "续期失败：" + "；".join(failures))
        return EXIT_OK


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


def telegram_send(token: str, chat_id: str, text: str) -> None:
    body = urllib.parse.urlencode({"chat_id": chat_id, "text": text[:4096], "disable_web_page_preview": "true"}).encode("utf-8")
    req = urllib.request.Request(f"{TELEGRAM_API_BASE}/bot{token}/sendMessage", data=body,
                                 headers={"Content-Type": "application/x-www-form-urlencoded"})
    with urllib.request.urlopen(req, timeout=20) as resp:
        payload = json.loads(resp.read().decode("utf-8"))
    if not payload.get("ok"):
        raise RuntimeError(f"Telegram 返回错误：{payload.get('description')}")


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
    try:
        for text in messages:
            telegram_send(TG_BOT_TOKEN, TG_CHAT_ID, text)
    except Exception as e:  # 通知失败不能影响主流程的退出码
        log.warning("Telegram 通知发送失败：%s", e)
        return
    log.info("Telegram 通知已发送（%d 条）。", len(messages))


# ---------- 入口 ----------

def main() -> int:
    args = parse_args()
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)-7s %(message)s",
        datefmt="%H:%M:%S",
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)  # 不打印 httpx 自己的每条请求日志
    outcome = {"code": EXIT_FAIL, "account": "", "login_at": None, "servers": [], "detail": ""}
    try:
        if not API_KEY:
            raise ScriptError(EXIT_LOGIN, "未配置环境变量 API_KEY（面板 API 密钥，hydro_ 开头）。")
        code = run(args, outcome, resolve_proxy(args))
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
