"""Bilibili 浏览器登录与 Cookie 自动收集（Playwright 实现）。

打开一个无预存登录态的浏览器窗口,用户手动扫码/手机号/密码登录后,
自动检测登录成功并提取 Cookie 持久化到运行时设置。

优先使用系统已安装的 Google Chrome；没有可用 Chrome 时自动安装并使用
Playwright 托管的 Chromium。浏览器始终使用独立临时资料目录并启用 sandbox，
Cookie 仅从本次 Playwright 受控上下文中读取。
"""

from __future__ import annotations

import asyncio
import os
import re
import sqlite3
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from contextlib import closing
from pathlib import Path
from typing import TYPE_CHECKING, TypedDict

from loguru import logger
from sqlalchemy.exc import SQLAlchemyError

from app.core.process_control import run_cancellable
from app.core.sanitize import safe_exception_summary

if TYPE_CHECKING:
    from playwright.sync_api import BrowserContext, Cookie, Playwright


class LoginResult(TypedDict, total=False):
    """浏览器登录后台任务的可观察状态。"""

    status: str
    error: str
    stop: threading.Event
    notify: Callable[[str], None]


_BROWSER_INSTALL_LOCK = threading.Lock()

# 登录完成所需的 cookie key
_LOGIN_MARKER = "DedeUserID"
_BILIBILI_COOKIE_DOMAIN = "bilibili.com"


def _playwright_environment() -> dict[str, str]:
    """返回浏览器进程环境，并将 Portable 浏览器固定到程序目录。"""
    if os.environ.get("BLC_PORTABLE") == "1" and not os.environ.get("PLAYWRIGHT_BROWSERS_PATH"):
        browser_dir = (Path.cwd() / "vendor" / "playwright-browsers").resolve()
        os.environ["PLAYWRIGHT_BROWSERS_PATH"] = str(browser_dir)
    return os.environ.copy()


def _progress(result: LoginResult, status: str) -> None:
    result["status"] = status
    if "notify" in result:
        result["notify"](status)


def _install_playwright_chromium(result_store: LoginResult) -> None:
    """使用当前运行环境的 Python 安装 Playwright Chromium。"""
    _progress(result_store, "installing_browser")
    command = [sys.executable, "-m", "playwright", "install", "chromium"]
    logger.info("未找到可用的 Chrome，正在下载 Playwright Chromium。")
    with _BROWSER_INSTALL_LOCK:
        try:
            stop = result_store.get("stop")
            run_cancellable(
                command,
                check=True,
                timeout=900,
                env=_playwright_environment(),
                cancel_check=stop.is_set if stop else None,
            )
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError("Playwright Chromium 下载超过 15 分钟，请检查网络后重试。") from exc
        except subprocess.CalledProcessError as exc:
            raise RuntimeError(
                f"Playwright Chromium 下载失败（退出码 {exc.returncode}），请检查网络和磁盘空间后重试。"
            ) from exc
        except OSError as exc:
            raise RuntimeError(f"无法启动 Chromium 下载程序：{exc}") from exc
    _progress(result_store, "starting")


def _launch_login_context(
    playwright: Playwright,
    result_store: LoginResult,
    browser_error: type[Exception],
) -> BrowserContext:
    """优先启动系统 Chrome，不可用时安装并启动托管 Chromium。"""
    launch_options = {
        "user_data_dir": "",
        "headless": False,
        "args": ["--no-first-run", "--no-default-browser-check"],
        "chromium_sandbox": True,
        "viewport": {"width": 480, "height": 720},
        "locale": "zh-CN",
    }
    try:
        context = playwright.chromium.launch_persistent_context(channel="chrome", **launch_options)
        logger.info("使用系统 Google Chrome 打开 Bilibili 登录页。")
        return context
    except browser_error as exc:
        logger.info("系统 Google Chrome 不可用，将回退到 Playwright Chromium：{}", exc)

    managed_executable = Path(playwright.chromium.executable_path)
    if not managed_executable.is_file():
        _install_playwright_chromium(result_store)

    try:
        context = playwright.chromium.launch_persistent_context(**launch_options)
    except browser_error as exc:
        raise RuntimeError(f"Playwright Chromium 启动失败：{exc}") from exc
    logger.info("使用 Playwright Chromium 打开 Bilibili 登录页。")
    return context


def _get_bilibili_cookies(context: BrowserContext) -> list[Cookie]:
    """读取受控浏览器上下文中的 Cookie，并严格筛选 Bilibili 域。"""
    try:
        cookies = context.cookies()
    except Exception as exc:
        raise RuntimeError(f"无法从登录浏览器读取 Cookie：{exc}") from exc

    matched: list[Cookie] = []
    for cookie in cookies:
        domain = str(cookie.get("domain", "")).lower().lstrip(".")
        if domain == _BILIBILI_COOKIE_DOMAIN or domain.endswith(f".{_BILIBILI_COOKIE_DOMAIN}"):
            matched.append(cookie)
    return matched


def _extract_cookie_string(context: BrowserContext) -> str:
    """从 Playwright 上下文提取 Bilibili Cookie 并拼接为标准字符串。"""
    cookies = _get_bilibili_cookies(context)
    if not cookies:
        return ""
    parts = [f"{c['name']}={c['value']}" for c in cookies]
    return "; ".join(parts)


def _save_cookie(cookie_string: str) -> None:
    """将 Cookie 持久化到运行时设置,供取流和登录优先的弹幕等接口使用。"""
    from app.core import settings_store

    settings_store.set_setting("bilibili_cookie", cookie_string)
    # 安全摘要: 计数 + 键名列表, 不输出原始值
    kv_count = cookie_string.count(";") + 1 if cookie_string else 0
    keys = []
    for part in cookie_string.split(";"):
        part = part.strip()
        if "=" in part:
            keys.append(part.split("=", 1)[0].strip())
    key_list = ", ".join(keys[:10])
    if len(keys) > 10:
        key_list += f" ... (+{len(keys) - 10})"
    logger.info("Bilibili Cookie saved: {} kv pairs, keys=[{}]", kv_count, key_list)


def _login_task(result_store: LoginResult, persist: Callable[[str], None]) -> None:
    """浏览器上下文仅在所属线程中打开和关闭。"""
    stop = result_store["stop"]
    try:
        from playwright.sync_api import Error as PlaywrightError
        from playwright.sync_api import sync_playwright
    except ImportError:
        result_store["error"] = (
            "当前运行环境缺少 Playwright。Portable 用户请执行 --repair；源码环境请安装 Web 依赖：pip install '.[web]'。"
        )
        return

    try:
        _playwright_environment()
        if stop.is_set():
            return
        with sync_playwright() as p, closing(_launch_login_context(p, result_store, PlaywrightError)) as context:
            if stop.is_set():
                return
            page = context.pages[0]
            # 先清除所有 cookie（确保无残留）
            context.clear_cookies()

            _progress(result_store, "waiting")
            page.goto("https://passport.bilibili.com/login", timeout=30000, wait_until="domcontentloaded")
            logger.info("Bilibili 登录页已打开,请在浏览器中完成登录。")

            # 轮询检测登录成功:检查 cookie 中是否出现 DedeUserID
            logged_in = False
            deadline = time.monotonic() + 120
            while time.monotonic() < deadline and not stop.is_set():
                cookies = _get_bilibili_cookies(context)
                for c in cookies:
                    if c["name"] == _LOGIN_MARKER and c["value"]:
                        logged_in = True
                        break
                if logged_in:
                    break
                if stop.wait(1.5):
                    return

            if not logged_in:
                result_store["error"] = "登录超时（2 分钟）,未检测到 Bilibili 登录态。"
                return

            # 等待页面稳定,确保所有 cookie 写入完毕
            if stop.wait(2):
                return

            cookie_str = _extract_cookie_string(context)
            if cookie_str and _LOGIN_MARKER.lower() in cookie_str.lower():
                if stop.is_set():
                    return
                persist(cookie_str)
                result_store["status"] = "done"
                logger.info("Bilibili 登录成功,Cookie 已自动保存。")
            else:
                result_store["error"] = "Cookie 提取失败,请重试。"

    except (PlaywrightError, RuntimeError, OSError, ValueError, sqlite3.Error, SQLAlchemyError) as exc:
        logger.opt(exception=exc).error("浏览器登录流程失败")
        result_store["error"] = safe_exception_summary(exc)


class LoginBusy(RuntimeError):
    """已有登录任务或服务正在停机。"""


class LoginThrottled(RuntimeError):
    """短时间内的失败次数超过限制。"""


class BrowserLogins:
    """串行管理本机浏览器，按来源限制失败次数并淘汰未领取的结果。"""

    def __init__(self) -> None:
        self._guard = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._last_id = 0
        self._status: dict[int, tuple[float, dict[str, str]]] = {}
        self._failures: dict[str, list[float]] = {}

    def _prune(self, now: float) -> None:
        self._status = {k: v for k, v in self._status.items() if v[0] > now}
        for ip, times in list(self._failures.items()):
            if recent := [t for t in times if now - t < 300]:
                self._failures[ip] = recent
            else:
                del self._failures[ip]

    def _failed(self, ip: str, now: float) -> None:
        if ip not in self._failures and len(self._failures) >= 1024:
            del self._failures[next(iter(self._failures))]
        self._failures.setdefault(ip, []).append(now)

    def _run(self, task_id: int, ip: str, persist: Callable[[str], None]) -> None:
        def report(stage: str) -> None:
            with self._guard:
                self._status[task_id] = (float("inf"), {"status": stage})

        result: LoginResult = {"stop": self._stop, "notify": report}
        try:
            _login_task(result, persist)
        finally:
            with self._guard:
                now = time.monotonic()
                if self._stop.is_set():
                    self._status.pop(task_id, None)
                elif result.get("status") == "done" and "error" not in result:
                    self._status[task_id] = (now + 300, {"status": "done"})
                else:
                    self._failed(ip, now)
                    self._status[task_id] = (
                        now + 300,
                        {"status": "failed", "error": result.get("error", "登录任务异常结束")},
                    )

    def start(self, ip: str, persist: Callable[[str], None]) -> dict[str, int | str]:
        """持锁完成限流、登记和启动，失败时撤销登记。"""
        with self._guard:
            self._prune(time.monotonic())
            if self._stop.is_set() or (self._thread and self._thread.is_alive()):
                raise LoginBusy("已有浏览器登录任务或服务正在停止")
            if len(self._failures.get(ip, [])) >= 5:
                raise LoginThrottled("登录尝试过于频繁，请稍后再试")
            if len(self._status) >= 32:
                del self._status[next(iter(self._status))]
            self._last_id += 1
            task_id = self._last_id
            self._status[task_id] = (float("inf"), {"status": "starting"})
            worker = threading.Thread(target=self._run, args=(task_id, ip, persist), name="browser-login", daemon=True)
            try:
                worker.start()
            except (RuntimeError, OSError):
                self._status.pop(task_id)
                self._failed(ip, time.monotonic())
                raise
            self._thread = worker
            return {"task_id": task_id, "status": "starting"}

    def status(self, task_id: int) -> dict[str, str]:
        """完成或失败的结果只领取一次，不返回浏览器凭据。"""
        with self._guard:
            self._prune(time.monotonic())
            item = self._status.get(task_id)
            if item is None:
                return {"status": "not_found"}
            if item[1]["status"] in {"done", "failed"}:
                del self._status[task_id]
            return dict(item[1])

    async def open(self) -> None:
        """启动新一轮服务前确认旧线程没有继续运行。"""
        with self._guard:
            if self._thread and self._thread.is_alive():
                raise LoginBusy("上次浏览器登录尚未退出")
            self._stop.clear()

    def request_stop(self) -> None:
        """停止接单并唤醒浏览器等待。"""
        with self._guard:
            self._stop.set()

    async def stop(self) -> None:
        """在监管器的关闭期限内等待浏览器物理退出。"""
        self.request_stop()
        with self._guard:
            worker = self._thread
        while worker and worker.is_alive():
            await asyncio.sleep(0.05)
        with self._guard:
            self._thread = None
            self._status.clear()
            self._failures.clear()


browser_logins = BrowserLogins()


def get_cookie_info() -> dict:
    """获取当前已保存的 Cookie 摘要信息（不暴露完整值）。

    :returns: ``{has_cookie, uid?, hint?}``。
    """
    from app.core.cookie import get_bilibili_cookie

    raw = get_bilibili_cookie()

    # 有 Cookie 字符串不代表已经取得登录凭据，至少应有非空的 SESSDATA。
    if not raw:
        return {"has_cookie": False}

    fields = {}
    for part in raw.split(";"):
        key, separator, value = part.strip().partition("=")
        if separator and value.strip():
            fields[key.strip().casefold()] = value.strip()
    if not fields.get("sessdata"):
        return {"has_cookie": False, "hint": "已保存的 Cookie 缺少 SESSDATA，请重新扫码登录。"}
    value = fields.get("dedeuserid", "")
    uid = value if re.fullmatch(r"[0-9]+", value) else None

    return {
        "has_cookie": True,
        "uid": uid,
    }
