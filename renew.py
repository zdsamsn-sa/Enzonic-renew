#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Enzonic 自动保活脚本
- 访问机器人 Bot 页 (/s/<id>/bot)，兼容中英文「让我的机器人保持在线 / Keep my bot online」
- 自动关闭 Android App / 横幅弹窗
- 识别「已续费，下一次签到将在 X 后开放」冷却态，正常退出 exit 0
- 自动保存 storage_state 并调用 gh secret set 更新 ENZONIC_STATE_JSON
"""

import os
import sys
import re
import json
import asyncio
import subprocess
import tempfile
import traceback
from datetime import datetime
from pathlib import Path
import requests

try:
    from patchright.async_api import async_playwright
    DRIVER_NAME = "Patchright (Async)"
except ImportError:
    from playwright.async_api import async_playwright
    DRIVER_NAME = "Playwright (Async)"

try:
    from patchright_turnstile import solve_turnstile_sync
    HAS_SOLVER = True
except ImportError:
    HAS_SOLVER = False

try:
    from deflare import Solver
    HAS_DEFLARE = True
except ImportError:
    HAS_DEFLARE = False

BASE_URL = "https://panel.enzonic.com"
# 默认指向 Bot 签到页；可通过 ENZONIC_SERVER_URL 覆盖
DEFAULT_TARGET_URL = "https://panel.enzonic.com/s/9d802644/bot"
TARGET_URL = (os.environ.get("ENZONIC_SERVER_URL") or DEFAULT_TARGET_URL).strip()
SCREENSHOT_DIR = "./screenshots"
LOCAL_STATE_FILE = "state.json"


def now_str():
    return datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S")


def clean_and_ensure_dir(path):
    if os.path.exists(path):
        for f in os.listdir(path):
            fp = os.path.join(path, f)
            if os.path.isfile(fp):
                try:
                    os.unlink(fp)
                except Exception:
                    pass
    else:
        os.makedirs(path)


def send_tg_message(text):
    token = (os.environ.get("TG_BOT_TOKEN") or "").strip()
    chat = (os.environ.get("TG_CHAT_ID") or "").strip()
    if not token or not chat:
        return False
    try:
        r = requests.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            json={"chat_id": chat, "text": text, "parse_mode": "HTML"},
            timeout=30,
        )
        return r.status_code == 200
    except Exception:
        return False


def send_tg_photo(path, caption=""):
    token = (os.environ.get("TG_BOT_TOKEN") or "").strip()
    chat = (os.environ.get("TG_CHAT_ID") or "").strip()
    if not token or not chat:
        return False
    if not os.path.exists(path):
        return send_tg_message(caption)
    try:
        with open(path, "rb") as f:
            r = requests.post(
                f"https://api.telegram.org/bot{token}/sendPhoto",
                data={"chat_id": chat, "caption": caption[:1024], "parse_mode": "HTML"},
                files={"photo": f},
                timeout=30,
            )
        return r.status_code == 200 or send_tg_message(caption)
    except Exception:
        return send_tg_message(caption)


# ==================== Turnstile ====================

async def safe_handle_turnstile(page):
    if HAS_DEFLARE:
        try:
            present = await Solver.is_challenge_present(page, backend="patchright")
            if not present:
                return False
        except Exception:
            pass
    if await handle_turnstile_by_solver(page):
        return True
    return await handle_turnstile_local(page)


async def handle_turnstile_by_solver(page):
    peak_key = (os.environ.get("PEAK_API_KEY") or "").strip()
    if not HAS_SOLVER or not peak_key:
        return False
    sitekey = None
    try:
        el = page.locator("[data-sitekey]").first
        if await el.count() > 0:
            sitekey = await el.get_attribute("data-sitekey")
    except Exception:
        pass
    if not sitekey:
        for frame in page.frames:
            if "challenges.cloudflare.com" in frame.url:
                m = re.search(r"sitekey=([^&]+)", frame.url)
                if m:
                    sitekey = m.group(1)
                    break
    if not sitekey:
        return False
    try:
        token = await asyncio.to_thread(
            solve_turnstile_sync,
            page,
            api_key=peak_key,
            sitekey=sitekey,
            proxy=os.environ.get("NODE_LINK"),
            timeout=120.0,
        )
        if token:
            await page.wait_for_timeout(3000)
            return True
    except Exception as e:
        print(f"[!] Peak 解算异常: {e}")
    return False


async def handle_turnstile_local(page):
    if not HAS_DEFLARE:
        return False
    try:
        success = await Solver.expectAndBypass(
            page, backend="patchright", wait_seconds=5, max_attempts=6
        )
        if success:
            await page.wait_for_timeout(3000)
            return True
    except Exception as e:
        print(f"[!] deflare 异常: {e}")
    return False


# ==================== 弹窗关闭 & 登录态 ====================

async def dismiss_modals(page):
    """关闭 Android App 推广弹窗、调查横幅等遮挡层"""
    selectors = [
        "button:has-text('Not now')",
        "button:has-text('Not Now')",
        "button:has-text('Maybe later')",
        "button:has-text('暂不')",
        "button:has-text('以后再说')",
        "button:has-text('Close')",
        "[aria-label='Close']",
    ]
    closed_any = False
    for sel in selectors:
        try:
            loc = page.locator(sel)
            count = await loc.count()
            for i in range(count):
                item = loc.nth(i)
                if await item.is_visible():
                    await item.click(force=True)
                    print(f"[i] 已关闭弹窗: {sel}")
                    await page.wait_for_timeout(800)
                    closed_any = True
        except Exception:
            continue
    return closed_any


async def is_login_expired(page):
    url = (page.url or "").lower()
    if any(k in url for k in ["/auth", "/sign-in", "/login"]):
        return True
    try:
        for text in ["Sign in to Enzonic", "登录 Enzonic", "Sign in"]:
            if await page.locator(f"text={text}").count() > 0:
                return True
    except Exception:
        pass
    return False


def extract_base_server_url(url):
    """兼容 /s/<id> 与 /server/<id>"""
    m = re.search(r"(https://panel\.enzonic\.com/(?:s|server)/[0-9a-zA-Z]+)", url or "")
    return m.group(1) if m else None


def get_bot_url(url):
    base = extract_base_server_url(url) or extract_base_server_url(TARGET_URL)
    if base:
        return f"{base}/bot" if not base.endswith("/bot") else base
    return url


# ==================== 冷却/已签到识别 ====================

async def get_page_text(page):
    try:
        return (await page.evaluate("() => (document.body && document.body.innerText) || ''")).lower()
    except Exception:
        return ""


def is_checkin_cooldown(text):
    """
    识别 Enzonic 已签到/冷却文案：
    - 已续费。下一次签到将在 11 h 48 min 后开放
    - Next check-in available in ...
    """
    if not text:
        return False
    keys = [
        "下一次签到将在",
        "下一次签到",
        "已续费",
        "next check-in",
        "check-in opens in",
        "check-in available in",
        "cooldown",
    ]
    return any(k in text for k in keys)


# ==================== 保活按钮查找与点击 ====================

async def find_keep_online_button(page):
    """
    精确匹配保活按钮：
    - 中文：让我的机器人保持在线 / 保持在线 / 保持上线
    - 英文：Keep my bot online / Keep online
    """
    patterns = [
        re.compile(r"^\s*让我的机器人保持在线\s*$"),
        re.compile(r"^\s*保持在线\s*$"),
        re.compile(r"^\s*保持上线\s*$"),
        re.compile(r"^\s*keep\s+my\s+bot\s+online\s*$", re.I),
        re.compile(r"^\s*keep\s+online\s*$", re.I),
    ]

    for pat in patterns:
        # 1. role=button 精确匹配
        try:
            btn = page.get_by_role("button", name=pat).first
            if await btn.count() > 0 and await btn.is_visible():
                return btn
        except Exception:
            pass

        # 2. button / a / [role=button] 文本过滤
        try:
            loc = page.locator("button, a, [role='button']").filter(has_text=pat).first
            if await loc.count() > 0 and await loc.is_visible():
                return loc
        except Exception:
            pass

    # 3. 兜底：按包含「保持在线 / keep.*online」的按钮模糊匹配
    try:
        loc = page.locator("button, [role='button']").filter(
            has_text=re.compile(r"(保持在线|保持上线|keep.*online)", re.I)
        ).first
        if await loc.count() > 0 and await loc.is_visible():
            return loc
    except Exception:
        pass

    return None


async def click_keep_online(page):
    """执行保活签到逻辑，返回 (ok, detail)"""
    # 关闭弹窗
    await dismiss_modals(page)
    await page.wait_for_timeout(1000)

    # 确保在 /bot 页面
    bot_url = get_bot_url(page.url or TARGET_URL)
    if "/bot" not in (page.url or "").lower():
        print(f"[i] 当前不在 Bot 页，导航到: {bot_url}")
        try:
            await page.goto(bot_url, wait_until="domcontentloaded", timeout=45000)
            await page.wait_for_timeout(5000)
            await dismiss_modals(page)
        except Exception as e:
            print(f"[!] 导航 Bot 页异常: {e}")

    # 先检测是否已在冷却期（例如刚签过，显示“下一次签到将在 ... 后开放”）
    text_before = await get_page_text(page)
    if "下一次签到将在" in text_before or "next check-in" in text_before:
        print("[i] 页面显示「下一次签到将在…后开放」，当前处于冷却期，无需重复点击")
        return True, "未到下一次签到时间（冷却中）"

    btn = await find_keep_online_button(page)

    # 如果仍未找到，再尝试回到服务器基础页 -> 点击「机器人」标签
    if btn is None:
        print("[i] 未直接找到按钮，尝试通过侧边栏进入「机器人 / Bot」页...")
        try:
            nav = page.locator("a:has-text('机器人'), button:has-text('机器人'), a:has-text('Bot')").first
            if await nav.count() > 0 and await nav.is_visible():
                await nav.click(force=True)
                await page.wait_for_timeout(4000)
                await dismiss_modals(page)
                btn = await find_keep_online_button(page)
        except Exception:
            pass

    if btn is None:
        # 再次检查是否是冷却/已续费
        text_now = await get_page_text(page)
        if is_checkin_cooldown(text_now):
            print("[i] 页面包含签到冷却/已续费文案，视为未到时间")
            return True, "已签到（冷却中）"
        print("[!] 仍未找到保活按钮，请查看 before.png")
        return False, "未找到保活按钮"

    # 检查按钮禁用态
    try:
        if await btn.is_disabled():
            print("[i] 保活按钮处于禁用态（冷却中）")
            return True, "保活按钮禁用（未到时间）"
    except Exception:
        pass

    try:
        await btn.scroll_into_view_if_needed()
        await page.wait_for_timeout(800)
        print("    👆 点击「让我的机器人保持在线 / Keep online」...")
        await btn.click(force=True)
        await page.wait_for_timeout(5000)

        # 可能触发 Turnstile
        await safe_handle_turnstile(page)

        # 确认弹窗
        confirm = page.locator(
            "[role='dialog'] button:has-text('Confirm'), "
            "[role='dialog'] button:has-text('Continue'), "
            "[role='dialog'] button:has-text('Yes'), "
            "[role='dialog'] button:has-text('OK'), "
            "[role='dialog'] button:has-text('确认')"
        )
        if await confirm.count() > 0 and await confirm.first.is_visible():
            print("    [*] 点击确认弹窗")
            await confirm.first.click(force=True)
            await page.wait_for_timeout(4000)

        await page.wait_for_timeout(3000)

        # 验证结果
        text_after = await get_page_text(page)
        if (
            "下一次签到将在" in text_after
            or "已续费" in text_after
            or "next check-in" in text_after
        ):
            print("[✓] 已显示「已续费 / 下一次签到将在...」，保活成功")
            return True, "保活成功（已进入下一次签到冷却）"

        still = await find_keep_online_button(page)
        if still is None:
            print("[✓] 保活按钮已消失，保活成功")
            return True, "保活按钮已消失"

        try:
            if await still.is_disabled():
                print("[✓] 保活按钮已禁用，保活成功")
                return True, "保活按钮已禁用"
        except Exception:
            pass

        print("[i] 按钮仍可见，请结合 after.png 确认")
        return True, "已点击保活按钮（请结合截图确认）"

    except Exception as e:
        print(f"[!] 点击保活按钮异常: {e}")
        return False, f"点击异常: {e}"


# ==================== 状态精简与 Secret 更新 ====================

def compact_state(state):
    compact = {"cookies": [], "origins": []}
    for c in state.get("cookies", []):
        domain = (c.get("domain") or "").lower()
        name = (c.get("name") or "").lower()
        if "enzonic.com" in domain or name.startswith(("__client", "__session", "clerk")):
            compact["cookies"].append(c)
    for o in state.get("origins", []):
        origin = (o.get("origin") or "").lower()
        if "enzonic.com" in origin:
            compact["origins"].append(o)
    return compact


def update_github_secret_from_state(state_dict):
    pat = (os.environ.get("GH_PAT") or "").strip()
    if not pat:
        return False, "未配置 GH_PAT，无法自动更新 Secret"
    repo = (os.environ.get("GITHUB_REPOSITORY") or "").strip()
    if not repo:
        return False, "缺少 GITHUB_REPOSITORY 环境变量"
    try:
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", suffix=".json", delete=False) as tf:
            json.dump(state_dict, tf, ensure_ascii=False, indent=2)
            temp_path = tf.name

        env = os.environ.copy()
        env["GH_TOKEN"] = pat

        with open(temp_path, "rb") as f:
            result = subprocess.run(
                ["gh", "secret", "set", "ENZONIC_STATE_JSON", "--repo", repo],
                stdin=f,
                env=env,
                capture_output=True,
                text=True,
                timeout=60,
            )

        try:
            os.unlink(temp_path)
        except Exception:
            pass

        if result.returncode == 0:
            return True, "ENZONIC_STATE_JSON 已自动更新"
        err = (result.stderr or result.stdout or "").strip()
        return False, f"gh secret set 失败: {err}"
    except Exception as e:
        return False, f"更新 Secret 异常: {e}"


# ==================== 主流程 ====================

async def main_async():
    state_json = (os.environ.get("ENZONIC_STATE_JSON") or "").strip()
    if not state_json and os.path.exists(LOCAL_STATE_FILE):
        print(f"[i] 读取本地 {LOCAL_STATE_FILE}")
        state_json = Path(LOCAL_STATE_FILE).read_text(encoding="utf-8").strip()

    if not state_json:
        print("[✗] 未提供 ENZONIC_STATE_JSON，且本地无 state.json")
        sys.exit(1)

    try:
        state = json.loads(state_json)
    except Exception as e:
        print(f"[✗] state JSON 解析失败: {e}")
        sys.exit(1)

    clean_and_ensure_dir(SCREENSHOT_DIR)
    print(f"[*] 引擎: {DRIVER_NAME}")
    print(f"[*] 目标 URL: {TARGET_URL}")

    async with async_playwright() as p:
        browser = None
        try:
            has_display = bool(os.environ.get("DISPLAY")) or (sys.platform == "win32")
            use_headless = not has_display
            print(f"[*] 启动浏览器 (headless={use_headless})...")

            browser = await p.chromium.launch(
                headless=use_headless,
                args=[
                    "--no-sandbox",
                    "--disable-dev-shm-usage",
                    "--disable-blink-features=AutomationControlled",
                ],
            )
            context = await browser.new_context(
                viewport={"width": 1366, "height": 900},
                locale="zh-CN",
                storage_state=state,
            )
            page = await context.new_page()

            print("[*] 访问目标页面...")
            try:
                await page.goto(TARGET_URL, wait_until="domcontentloaded", timeout=60000)
            except Exception as e:
                print(f"[!] 导航异常: {e}")

            try:
                await page.wait_for_load_state("networkidle", timeout=15000)
            except Exception:
                pass
            await page.wait_for_timeout(6000)

            # 关闭 Android App 等弹窗
            await dismiss_modals(page)
            await page.wait_for_timeout(1000)

            await page.screenshot(path=f"{SCREENSHOT_DIR}/before.png", full_page=True)

            if await is_login_expired(page):
                msg = (
                    f"⚠️ <b>Enzonic 登录态已失效</b> ({now_str()})\n\n"
                    "请重新导出 state.json 并更新 Secret <code>ENZONIC_STATE_JSON</code>。"
                )
                print(msg)
                send_tg_message(msg)
                sys.exit(1)

            await safe_handle_turnstile(page)

            ok, detail = await click_keep_online(page)

            await page.wait_for_timeout(4000)
            after_pic = f"{SCREENSHOT_DIR}/after.png"
            await page.screenshot(path=after_pic, full_page=True)

            # 无论是否冷却，只要登录态正常，都刷新并更新 Secret，保持会话活跃
            secret_msg = "未更新 Secret"
            try:
                raw_new_state = await context.storage_state()
                compact_new = compact_state(raw_new_state)
                with open(LOCAL_STATE_FILE, "w", encoding="utf-8") as f:
                    json.dump(compact_new, f, ensure_ascii=False, indent=2)
                _, secret_msg = update_github_secret_from_state(compact_new)
                print(f"[i] Secret 自动更新: {secret_msg}")
            except Exception as e:
                secret_msg = f"保存/更新状态异常: {e}"
                print(f"[!] {secret_msg}")

            status_line = f"✅ 保活流程完成: {detail}" if ok else f"❌ 保活失败: {detail}"
            title = f"Enzonic 保活报告 ({now_str()})"
            content = f"<b>{title}</b>\n\n{status_line}\n{secret_msg}"

            print("\n" + title)
            print(status_line)
            print(secret_msg)

            if os.path.exists(after_pic):
                send_tg_photo(after_pic, content)
            else:
                send_tg_message(content)

            if not ok:
                sys.exit(1)

        except Exception as global_e:
            print(f"[✗] 全局异常: {global_e}")
            traceback.print_exc()
            sys.exit(1)
        finally:
            if browser:
                await browser.close()
                print("[*] 浏览器已释放")


if __name__ == "__main__":
    try:
        asyncio.run(main_async())
    except Exception as e:
        print(f"[✗] 启动失败: {e}")
        traceback.print_exc()
        sys.exit(1)
