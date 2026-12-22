#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Enzonic 自动保活脚本 (Cookie/State 注入 + 中英文按钮兼容 + 自动刷新 Secret)
- 精确匹配中英文保活按钮 ("Keep online" / "让我的机器人保持在线")
- 自动关闭 Android App 推广弹窗
- 冷却期正常退出 exit 0，不误报失败
- 保活后自动保存 storage_state 并调用 gh secret set 更新 ENZONIC_STATE_JSON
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
# 默认直接指向机器人的概览/保活页（用户截图中的路径格式）
TARGET_URL = (os.environ.get("ENZONIC_SERVER_URL") or "https://panel.enzonic.com/s/9d802644/bot").strip()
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


# ==================== 弹窗与登录态 ====================

async def dismiss_promo_modal(page):
    """关闭可能遮挡页面的推广弹窗（如 Android App 推广）"""
    dismiss_selectors = [
        "button:has-text('Not now')",
        "button:has-text('Maybe later')",
        "button:has-text('Close')",
        "[aria-label='Close']",
        "button:has-text('暂不')",
    ]
    for sel in dismiss_selectors:
        try:
            loc = page.locator(sel).first
            if await loc.count() > 0 and await loc.is_visible():
                await loc.click(force=True)
                print(f"[i] 已关闭弹窗: {sel}")
                await page.wait_for_timeout(1500)
                return True
        except Exception:
            continue
    return False


async def is_login_expired(page):
    url = (page.url or "").lower()
    if any(k in url for k in ["/auth", "/sign-in", "/login"]):
        return True
    try:
        cnt = await page.locator("text=Sign in to Enzonic").count()
        return cnt > 0
    except Exception:
        return False


def extract_base_server_url(url):
    m = re.search(r"(https://panel\.enzonic\.com/s/[0-9a-zA-Z]+)", url or "")
    return m.group(1) if m else None


# ==================== 保活核心 ====================

async def find_keep_online_button(page):
    """
    精确查找保活按钮，兼容中英文及按钮内包含图标的情况。
    匹配模式：
      - 英文: "Keep online"
      - 中文: "让我的机器人保持在线" / "保持在线" / "保持上线"
    """
    patterns = [
        re.compile(r"^\s*keep\s*online\s*$", re.I),
        re.compile(r"^\s*让我的机器人保持在线\s*$"),
        re.compile(r"^\s*保持在线\s*$"),
        re.compile(r"^\s*保持上线\s*$"),
    ]

    for pat in patterns:
        # 方式1: role=button
        try:
            btn = page.get_by_role("button", name=pat).first
            if await btn.count() > 0 and await btn.is_visible():
                return btn
        except Exception:
            pass
        # 方式2: 可点击元素
        try:
            loc = page.locator("button, a, [role='button']").filter(has_text=pat).first
            if await loc.count() > 0 and await loc.is_visible():
                return loc
        except Exception:
            pass

    return None


async def click_keep_online(page):
    """查找并点击保活按钮；处理弹窗和冷却状态"""
    # 先关闭推广弹窗
    await dismiss_promo_modal(page)

    btn = await find_keep_online_button(page)

    if btn is None:
        print("[i] 当前页未找到保活按钮，尝试导航到机器人概览页...")
        base_url = extract_base_server_url(TARGET_URL) or extract_base_server_url(page.url)
        if base_url:
            overview_url = f"{base_url}/bot"
            print(f"    -> 导航到: {overview_url}")
            try:
                await page.goto(overview_url, wait_until="domcontentloaded", timeout=45000)
            except Exception:
                pass
            try:
                await page.wait_for_load_state("networkidle", timeout=15000)
            except Exception:
                pass
            await page.wait_for_timeout(5000)
            await dismiss_promo_modal(page)
            btn = await find_keep_online_button(page)

    if btn is None:
        # 检查页面是否显示冷却倒计时（已续费，下一次签到 X 后开放）
        body_text = (await page.evaluate("() => document.body.innerText || ''")).lower()
        if any(k in body_text for k in ("下一次签到", "next check-in", "available in", "cooldown")):
            print("[i] 页面显示冷却倒计时，当前无需保活")
            return True, "未到续期时间（冷却中）"
        print("[!] 仍未找到保活按钮，请查看 before.png")
        return False, "未找到保活按钮"

    # 检查按钮是否被禁用
    try:
        if await btn.is_disabled():
            print("[i] 保活按钮已禁用，可能处于冷却期")
            return True, "保活按钮已禁用（未到续期时间）"
    except Exception:
        pass

    try:
        await btn.scroll_into_view_if_needed()
        await page.wait_for_timeout(800)
        print("    👆 找到保活按钮，点击...")
        await btn.click(force=True)
        await page.wait_for_timeout(5000)

        await safe_handle_turnstile(page)

        # 处理确认弹窗
        confirm = page.locator(
            "[role='dialog'] button:has-text('Confirm'), "
            "[role='dialog'] button:has-text('Continue'), "
            "[role='dialog'] button:has-text('Yes'), "
            "[role='dialog'] button:has-text('OK'), "
            "[role='dialog'] button:has-text('确认')"
        )
        if await confirm.count() > 0 and await confirm.first.is_visible():
            print("    [*] 检测到确认弹窗，点击确认...")
            await confirm.first.click(force=True)
            await page.wait_for_timeout(4000)

        await page.wait_for_timeout(3000)

        # 检查结果：按钮消失 / 禁用 / 页面出现冷却文案
        still = await find_keep_online_button(page)
        if still is None:
            print("[✓] 保活按钮已消失，保活成功")
            return True, "保活按钮已点击且消失"

        try:
            if await still.is_disabled():
                print("[✓] 保活按钮已禁用，保活成功")
                return True, "保活按钮已点击且禁用"
        except Exception:
            pass

        # 检查页面是否出现冷却倒计时
        body_text = (await page.evaluate("() => document.body.innerText || ''")).lower()
        if any(k in body_text for k in ("下一次签到", "next check-in", "available in")):
            print("[✓] 页面已显示下次签到倒计时，保活成功")
            return True, "保活成功，已进入冷却倒计时"

        print("[i] 按钮仍可见，请通过 after.png 确认")
        return True, "已点击保活按钮，请结合截图确认"
    except Exception as e:
        print(f"[!] 点击保活按钮异常: {e}")
        return False, f"点击异常: {e}"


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
                stdin=f, env=env, capture_output=True, text=True, timeout=60,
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
                args=["--no-sandbox", "--disable-dev-shm-usage"],
            )
            context = await browser.new_context(
                viewport={"width": 1366, "height": 900},
                locale="zh-CN",  # 使用中文 locale，按钮为中文
                storage_state=state,
            )
            page = await context.new_page()

            print(f"[*] 访问目标页面...")
            try:
                await page.goto(TARGET_URL, wait_until="domcontentloaded", timeout=60000)
            except Exception as e:
                print(f"[!] 导航异常: {e}")

            try:
                await page.wait_for_load_state("networkidle", timeout=15000)
            except Exception:
                pass
            await page.wait_for_timeout(6000)
            await dismiss_promo_modal(page)
            await page.screenshot(path=f"{SCREENSHOT_DIR}/before.png", full_page=True)

            if await is_login_expired(page):
                msg = (
                    f"⚠️ <b>Enzonic 登录态已失效</b> ({now_str()})\n\n"
                    "请在本地重新运行 <code>export_state.py</code>，"
                    "并把新 <code>state.json</code> 更新到 Secret <code>ENZONIC_STATE_JSON</code>。"
                )
                print(msg)
                send_tg_message(msg)
                sys.exit(1)

            await safe_handle_turnstile(page)

            clicked, detail = await click_keep_online(page)

            await page.wait_for_timeout(4000)
            after_pic = f"{SCREENSHOT_DIR}/after.png"
            await page.screenshot(path=after_pic, full_page=True)

            secret_msg = "未更新 Secret"
            if clicked:
                try:
                    raw_new_state = await context.storage_state()
                    compact_new = compact_state(raw_new_state)
                    with open(LOCAL_STATE_FILE, "w", encoding="utf-8") as f:
                        json.dump(compact_new, f, ensure_ascii=False, indent=2)
                    ok_sec, secret_msg = update_github_secret_from_state(compact_new)
                    print(f"[i] Secret 自动更新: {secret_msg}")
                except Exception as e:
                    secret_msg = f"保存/更新状态异常: {e}"
                    print(f"[!] {secret_msg}")

            # 冷却期也视为成功，不报错
            status_line = f"✅ 保活已执行: {detail}" if clicked else f"❌ 保活失败: {detail}"
            title = f"Enzonic 保活报告 ({now_str()})"
            content = f"<b>{title}</b>\n\n{status_line}\n{secret_msg}"

            print("\n" + title)
            print(status_line)
            print(secret_msg)

            if os.path.exists(after_pic):
                send_tg_photo(after_pic, content)
            else:
                send_tg_message(content)

            if not clicked:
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
