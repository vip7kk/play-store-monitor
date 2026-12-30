#!/usr/bin/env python3
"""
Google Play Store 上架监控 + Telegram 提醒机器人

运行模式：
  - Actions 模式（默认）：单次检查后退出，适合 GitHub Actions 定时触发
  - 本地持续模式：加 --daemon 参数，循环运行不退出

配置来源：
  - 优先从环境变量读取（适合 Actions Secrets）
  - 环境变量缺失时从 config.json 读取（适合本地运行）

特色功能：
  - 按应用配置上架国家：每个应用必须指定上架目标国家，只查询配置的国家
  - 按上架状态配置查询频率：新纳入监控的应用 12h 内不查（自动记录首次发现时间，无需配置 version）；未上架应用工作日1h/周六2h一查、周日不查；已上架应用每天每小时一查（含周六周日，便于及时发现下架）
  - 包名强制加密：所有包名使用 Fernet 加密存储，GitHub 仓库中不暴露真实包名，明文推送后自动加密
  - 版本更新检测：已上架应用重新提审并上线新版本后，自动对比商店版本号并推送更新上线通知（连续两次查到同一新版本才确认，防抓取抖动误报）；版本号为 Varies with device 的应用改用商店页面更新日期检测（更新日期倒退视为缓存抖动，静默忽略不通知）；内置一次性基线重置常量 BASELINE_RESET_ONCE，用于修正历史误报污染的基线（静默、只执行一次）
  - 自动清理：应用上架后若再次下架，自动从 GitHub JSON 中删除该包名
  - Lark 同步播报（可选）：配置 LARK_WEBHOOK_URL 环境变量后，下架通知同步推送到飞书群；未配置时仅走 Telegram，不影响主流程
"""

import json
import time
import logging
import os
import sys
import argparse
import base64
import re
from datetime import datetime, timedelta
from pathlib import Path

import requests
from google_play_scraper import app as gp_app

# 复用 scraper 内部模块：一次请求既解析应用信息又提取更新日期，避免为日期单独再爬一次页面
# 若 scraper 版本升级导致内部路径变化，则降级到公开 app()（此时仅版本号检测可用）
try:
    from google_play_scraper.constants.request import Formats as _GPFormats
    from google_play_scraper.utils.request import get as _gp_get, DEFAULT_TIMEOUT as _GP_TIMEOUT
    from google_play_scraper.features.app import parse_dom as _gp_parse_dom
    from google_play_scraper.exceptions import NotFoundError as _GPNotFoundError
    CAN_REUSE_DOM = True
except Exception:
    CAN_REUSE_DOM = False

try:
    from cryptography.fernet import Fernet
    HAS_CRYPTO = True
except ImportError:
    HAS_CRYPTO = False

# ── 日志配置 ────────────────────────────────────────────────
LOG_DIR = Path(__file__).parent / "logs"
LOG_DIR.mkdir(exist_ok=True)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[
        logging.StreamHandler(sys.stdout),
        logging.FileHandler(LOG_DIR / "monitor.log", encoding="utf-8"),
    ],
)
logger = logging.getLogger(__name__)

# ── 路径 ────────────────────────────────────────────────────
BASE_DIR = Path(__file__).parent
CONFIG_PATH = BASE_DIR / "config.json"
STATE_PATH = BASE_DIR / "state.json"

DEFAULT_LANG = "en"  # 查询统一使用英文，避免语言问题

# 北京时间偏移（GitHub Actions 运行环境为 UTC，用 +8h 换算成北京时间判断周六/周日）
CN_OFFSET = timedelta(hours=8)


def cn_now(now: datetime) -> datetime:
    """将 UTC 时间转换为北京时间（用于周六/周日判断）"""
    return now + CN_OFFSET

# ── 国家码 → 完整国家名称映射 ────────────────────────────────
COUNTRY_NAMES = {
    "us": "美国", "cn": "中国", "jp": "日本", "kr": "韩国",
    "de": "德国", "fr": "法国", "gb": "英国", "uk": "英国",
    "in": "印度", "br": "巴西", "au": "澳大利亚", "ca": "加拿大",
    "th": "泰国", "vn": "越南", "id": "印度尼西亚", "my": "马来西亚",
    "ph": "菲律宾", "mx": "墨西哥", "es": "西班牙", "it": "意大利",
    "nl": "荷兰", "se": "瑞典", "pl": "波兰", "tr": "土耳其",
    "sa": "沙特阿拉伯", "ae": "阿联酋", "za": "南非",
    "ru": "俄罗斯", "tw": "中国台湾", "hk": "中国香港", "sg": "新加坡",
    "nz": "新西兰", "ie": "爱尔兰", "be": "比利时", "ch": "瑞士",
    "at": "奥地利", "pt": "葡萄牙", "gr": "希腊", "dk": "丹麦",
    "no": "挪威", "fi": "芬兰", "cz": "捷克", "hu": "匈牙利",
    "ro": "罗马尼亚", "bg": "保加利亚", "sk": "斯洛伐克", "hr": "克罗地亚",
    "si": "斯洛文尼亚", "lt": "立陶宛", "lv": "拉脱维亚", "ee": "爱沙尼亚",
    "il": "以色列", "eg": "埃及", "ng": "尼日利亚", "ke": "肯尼亚",
    "ar": "阿根廷", "cl": "智利", "co": "哥伦比亚", "pe": "秘鲁",
    "ve": "委内瑞拉", "pk": "巴基斯坦", "bd": "孟加拉国", "lk": "斯里兰卡",
}


def country_code_to_name(code: str) -> str:
    """将国家码转换为完整国家名称，未找到时返回原始代码"""
    return COUNTRY_NAMES.get(code.lower(), code)


def countries_to_names(codes: list[str]) -> list[str]:
    """将国家码列表转换为完整国家名称列表"""
    return [country_code_to_name(c) for c in codes]


# ── 包名加密/解密 ───────────────────────────────────────────
FERNET_PREFIX = "gAAAAA"  # Fernet 加密 token 固定前缀（version byte 0x80 → base64 "gAAAAA")


def is_fernet_token(s: str) -> bool:
    """判断字符串是否是 Fernet 加密 token"""
    return s.startswith(FERNET_PREFIX)


def decrypt_package_name(encrypted_str: str, encrypt_key: str) -> str:
    """
    强制解密 Fernet 加密的包名。
    encrypt_key 为空时直接报错退出，不允许明文包名运行。
    """
    if not encrypt_key:
        logger.error("缺少 ENCRYPT_KEY！包名强制加密模式下必须提供解密密钥")
        sys.exit(1)
    if not HAS_CRYPTO:
        logger.error("缺少 cryptography 库，无法解密包名")
        sys.exit(1)
    try:
        f = Fernet(encrypt_key.encode())
        return f.decrypt(encrypted_str.encode()).decode()
    except Exception as e:
        logger.error(f"包名解密失败: {e}")
        return encrypted_str


def encrypt_package_name(plain_str: str, encrypt_key: str) -> str:
    """
    加密包名为 Fernet 格式（用于写入 GitHub JSON）。
    """
    f = Fernet(encrypt_key.encode())
    return f.encrypt(plain_str.encode()).decode()


# ── 配置加载（环境变量优先，config.json 兜底）───────────
def load_config() -> dict:
    """
    优先从环境变量读取配置，缺失项从 config.json 补充。
    环境变量：
      TG_BOT_TOKEN, TG_CHAT_ID, GH_CONFIG_URL
      GH_TOKEN（用于自动修改 GitHub JSON）
      GITHUB_REPOSITORY（Actions 自动提供）
      ENCRYPT_KEY（包名加密密钥）
      MONITOR_INTERVAL
      LARK_WEBHOOK_URL（可选，飞书/Lark 自定义机器人 Webhook，配置后下架通知同步播报）
    """
    file_config = {}
    if CONFIG_PATH.exists():
        with open(CONFIG_PATH, "r", encoding="utf-8") as f:
            file_config = json.load(f)

    bot_token = os.environ.get("TG_BOT_TOKEN") or file_config.get("telegram", {}).get("bot_token", "")
    chat_id = os.environ.get("TG_CHAT_ID") or file_config.get("telegram", {}).get("chat_id", "")
    gh_url = os.environ.get("GH_CONFIG_URL") or file_config.get("github", {}).get("config_url", "")
    gh_token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN") or file_config.get("github", {}).get("token", "")
    encrypt_key = os.environ.get("ENCRYPT_KEY") or file_config.get("monitor", {}).get("encrypt_key", "")
    lark_webhook = os.environ.get("LARK_WEBHOOK_URL") or file_config.get("lark", {}).get("webhook_url", "")

    if not bot_token:
        logger.error("缺少 Bot Token！设置 TG_BOT_TOKEN 环境变量或在 config.json 中填写")
        sys.exit(1)
    if not chat_id:
        logger.error("缺少 Chat ID！设置 TG_CHAT_ID 环境变量或在 config.json 中填写")
        sys.exit(1)
    if not gh_url:
        logger.error("缺少 GitHub 配置 URL！设置 GH_CONFIG_URL 环境变量或在 config.json 中填写")
        sys.exit(1)
    if not encrypt_key:
        logger.error("缺少 ENCRYPT_KEY！包名强制加密模式下必须提供密钥")
        sys.exit(1)

    config = {
        "telegram": {
            "bot_token": bot_token,
            "chat_id": chat_id,
        },
        "lark": {
            "webhook_url": lark_webhook,
        },
        "github": {
            "config_url": gh_url,
            "token": gh_token,
            "repository": os.environ.get("GITHUB_REPOSITORY") or file_config.get("github", {}).get("repository", ""),
            "refresh_interval_minutes": int(
                os.environ.get("GH_REFRESH_INTERVAL") or file_config.get("github", {}).get("refresh_interval_minutes", 30)
            ),
        },
        "monitor": {
            "check_interval_minutes": int(
                os.environ.get("MONITOR_INTERVAL") or file_config.get("monitor", {}).get("check_interval_minutes", 10)
            ),
            "encrypt_key": encrypt_key,
        },
    }
    logger.info(f"配置加载完成 | Token: {bot_token[:10]}... | Chat ID: {chat_id} | GH Token: {'有' if gh_token else '无'} | 加密: {'有' if encrypt_key else '无'} | Lark: {'有' if lark_webhook else '未配置'}")
    return config


# ── 解析 GitHub raw URL → owner/repo/branch/path ───────────
def parse_gh_url(raw_url: str) -> dict:
    """
    从 GitHub raw URL 提取 owner, repo, branch, path。
    示例: https://raw.githubusercontent.com/vip7kk/play-store-monitor/main/monitor_apps.json
    """
    pattern = r"https://raw\.githubusercontent\.com/([^/]+)/([^/]+)/([^/]+)/(.+)"
    match = re.match(pattern, raw_url)
    if match:
        return {
            "owner": match.group(1),
            "repo": match.group(2),
            "branch": match.group(3),
            "path": match.group(4),
        }
    logger.warning(f"无法解析 GitHub URL: {raw_url}")
    return {}


# ── 从 GitHub 拉取监控列表 ──────────────────────────────────
def fetch_monitor_list(url: str, encrypt_key: str = "") -> list[dict]:
    """从 GitHub raw URL 拉取 JSON 文件，返回 app 列表（强制解密所有包名）"""
    try:
        resp = requests.get(url, timeout=30)
        resp.raise_for_status()
        data = resp.json()
        apps = data.get("apps", [])
        logger.info(f"从 GitHub 拉取到 {len(apps)} 个应用")

        # 强制解密所有包名（包名一律为加密格式）
        for app_cfg in apps:
            original = app_cfg.get("package_name")
            # 清理可能残留的 encrypted 字段
            if "encrypted" in app_cfg:
                del app_cfg["encrypted"]
            # package_name 是必填字段，缺少时跳过并报错
            if not original:
                logger.error(f"⚠️ 条目缺少必填字段 package_name，跳过: {app_cfg}")
                continue
            decrypted = decrypt_package_name(original, encrypt_key)
            if decrypted != original:
                app_cfg["package_name_decrypted"] = decrypted
                logger.info(f"包名已解密: {original[:20]}... → {decrypted}")
            else:
                logger.warning(f"包名解密结果与原文相同，可能密钥错误: {original[:20]}...")

        return apps
    except Exception as e:
        logger.error(f"拉取 GitHub 配置失败: {e}")
        return []


# ── 从已下载的详情页 HTML 提取「Updated on」日期（零额外请求）──
def extract_updated_date(dom: str) -> str:
    """
    从已下载的 Play 商店详情页 HTML 中提取「Updated on」日期（如 "Dec 15, 2026"）。
    只做字符串解析，不发起网络请求（HTML 由 check_play_store 同一次下载复用）。
    google-play-scraper 的 updated 字段常为 None、version 为 Varies with device，
    此日期作为这类应用检测版本更新的备用信号。找不到返回空字符串。
    """
    idx = dom.find("Updated on")
    if idx >= 0:
        m = re.search(r"[A-Z][a-z]{2} \d{1,2}, 20\d{2}", dom[idx:idx + 300])
        if m:
            return m.group(0)
    return ""


# ── 日期显示格式化：Dec 15, 2026 → 2026-12-15 ─────────────
_MONTH_ABBR = {
    "Jan": "01", "Feb": "02", "Mar": "03", "Apr": "04", "May": "05", "Jun": "06",
    "Jul": "07", "Aug": "08", "Sep": "09", "Oct": "10", "Nov": "11", "Dec": "12",
}


def format_display_date(date_str: str) -> str:
    """把商店页提取的英文日期（如 Dec 15, 2026）转成 2026-12-15；无法解析则原样返回。仅用于显示，不改 state 基线。"""
    m = re.fullmatch(r"([A-Z][a-z]{2}) (\d{1,2}), (\d{4})", (date_str or "").strip())
    if not m:
        return date_str
    mon, day, year = m.groups()
    mm = _MONTH_ABBR.get(mon)
    if not mm:
        return date_str
    return f"{year}-{mm}-{int(day):02d}"


# ── 判断更新日期是否真的变新（防止日期倒退误报）────────────
def is_date_newer(new_date: str, old_date: str) -> bool:
    """
    判断 new_date 是否严格晚于 old_date。
    两者先经 format_display_date 转成 YYYY-MM-DD，再按字符串比较（该格式字典序即日期顺序）。
    商店更新日期正常只会前进；出现倒退几乎都是 CDN 缓存/抓取抖动拿到旧页面，
    因此任一日期无法解析时保守返回 False——宁可不通知，也不误报。
    """
    a = format_display_date(new_date)
    b = format_display_date(old_date)
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", a) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", b):
        return False
    return a > b


# ── 一次性基线重置：修正被「日期倒退误报」污染的历史基线 ────
# 说明：旧版逻辑曾把更新日期基线写成倒退的旧值（如真实 Dec 16 被写成 Dec 15），
# 修复后若直接检测会把正确日期当成「前进」再误报一次。这里在下一轮运行时把受影响的
# 包基线强制写回查证过的真实日期，静默不通知，并打标记保证只执行一次。
# key 用 note 前缀（明文、非敏感，避免写明文包名）；匹配 "sh24" 或 "sh24/xxx"。
# 重置完成后可将本常量清空或删除；若需再触发一次，改 BASELINE_RESET_VERSION 即可。
BASELINE_RESET_VERSION = "20261216-v1"
BASELINE_RESET_ONCE = {
    "sh24": "Dec 16, 2026",   # com.shukfde.iuwftn
    "sh28": "Dec 15, 2026",   # com.trjhmfd.wefgyj
    "sh29": "Dec 16, 2026",   # com.tfnwj.duihetb
}


# ── 检查 Play Store 状态（多国查询）───────────────────────
def check_play_store(package_name: str, countries: list[str], real_package_name: str | None = None) -> dict | None:
    """
    用 google-play-scraper 在多个国家/地区查询应用详情。
    任一国家能搜到即视为已上架，返回第一个成功的详情。
    全部失败则返回 None（未上架）。
    
    real_package_name: 解密后的真实包名（用于实际查询 Play Store）
    package_name: 显示用的包名（可能是加密字符串）
    """
    query_pkg = real_package_name or package_name
    for country in countries:
        try:
            updated_date = ""
            if CAN_REUSE_DOM:
                # 一次请求下载详情页，既解析应用字段又提取更新日期（零额外请求）
                url = _GPFormats.Detail.build(app_id=query_pkg, lang=DEFAULT_LANG, country=country)
                try:
                    dom = _gp_get(url, timeout=_GP_TIMEOUT)
                except _GPNotFoundError:
                    url = _GPFormats.Detail.fallback_build(app_id=query_pkg, lang=DEFAULT_LANG)
                    dom = _gp_get(url, timeout=_GP_TIMEOUT)
                result = _gp_parse_dom(dom=dom, app_id=query_pkg, url=url)
                updated_date = extract_updated_date(dom)
            else:
                # 降级：内部模块不可用时用公开 API（无法提取更新日期，仅版本号检测可用）
                result = gp_app(app_id=query_pkg, lang=DEFAULT_LANG, country=country)
            info = {
                "title": result.get("title", ""),
                "score": result.get("score", 0),
                "installs": result.get("installs", ""),
                "version": result.get("version", ""),
                "free": result.get("free", True),
                "url": f"https://play.google.com/store/apps/details?id={query_pkg}",
                "found_in_country": country,
                # Varies with device 应用用更新日期作为更新检测信号
                "updated_date": updated_date,
            }
            logger.info(f"{query_pkg} 在 {country_code_to_name(country)} 找到上架")
            return info
        except Exception:
            continue

    logger.info(f"{query_pkg} 在所有 {len(countries)} 个国家均未找到")
    return None


# ── 查询频率调度 ──────────────────────────────────────────
def should_check_app(app_cfg: dict, prev_state: dict, now: datetime) -> tuple[bool, str]:
    """
    根据上架状态和当前时间判断是否应该检查某个应用。

    首次/更新识别规则（自动，无需配置 version 字段）：
      - 应用不在 state 中 → 新纳入监控，自动按首次提交处理：
        记录 first_seen_time，12 小时内不查询（给商店信息同步留时间）
      - 应用在 state 中 → 非首次提交；后续版本/日期更新由 store_version/updated_date 状态机检测

    查询频率规则（按北京时间）：
      - 已上架（state.live=true）：每天每小时查一次，含周六、周日（便于及时发现下架）
      - 未上架 / 尚未确认（state.live=false 或 None）：工作日每 1 小时，周六每 2 小时，周日不查询

    返回 (should_check, reason)
    """
    real_pkg = app_cfg.get("package_name_decrypted", app_cfg.get("package_name", ""))

    # 从 state 中获取历史信息：是否已上架 + 是否首次纳入监控
    prev = prev_state.get(real_pkg)
    is_live = bool(prev and prev.get("live") is True)

    # 周日：未上架（或尚未确认）的包不查；已上架的包仍每小时查，便于及时发现下架
    weekday = cn_now(now).weekday()  # 5=周六, 6=周日
    if weekday == 6 and not is_live:
        return False, "周日不查询（未上架）"

    if prev is None:
        # 新纳入监控的包：本轮跳过（run_check_cycle 会记录 first_seen_time），下轮起走 12h 延迟
        return False, "首次提交，尚未记录 first_seen_time，本轮跳过"

    # 首次纳入监控后 12 小时内不查询
    first_seen_time = prev.get("first_seen_time")
    if first_seen_time:
        try:
            first_seen_dt = datetime.fromisoformat(first_seen_time)
            hours_since_first = (now - first_seen_dt).total_seconds() / 3600
            if hours_since_first < 12:
                return False, f"首次提交后 {hours_since_first:.1f}h，12h内不查询"
        except (ValueError, TypeError):
            logger.warning(f"⚠️ {real_pkg} first_seen_time 格式无效: {first_seen_time}")

    # 确定查询间隔：已上架的包周六周日也按 1h；未上架仍是工作日 1h / 周六 2h
    is_weekend = weekday >= 5  # 5=周六, 6=周日
    if is_live and is_weekend:
        interval_hours = 1
    else:
        interval_hours = 2 if weekday == 5 else 1

    # 判断距上次检查的时间
    # 容差 5 分钟：cron 在整点后约 40~60s 触发，而 last_checked 记录的是上次
    # 运行的实际秒数，导致相邻两次的间隔恒比整小时少几十秒（如 1.999h）。
    # 不加容差会被误判为"未到间隔"而跳过，使实际查询频率比设定低一档。
    tolerance_hours = 5 / 60
    if prev and prev.get("last_checked"):
        try:
            last_dt = datetime.fromisoformat(prev["last_checked"])
            hours_since_last = (now - last_dt).total_seconds() / 3600
            if hours_since_last < interval_hours - tolerance_hours:
                return False, f"距上次检查 {hours_since_last:.1f}h，需间隔 {interval_hours}h"
        except (ValueError, TypeError):
            pass  # 格式错误，直接检查

    return True, ""


# ── 加载 / 保存状态 ────────────────────────────────────────
def load_state() -> dict:
    """加载上次保存的状态文件"""
    if STATE_PATH.exists():
        with open(STATE_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    return {}


def save_state(state: dict):
    """持久化状态到 state.json"""
    with open(STATE_PATH, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2, ensure_ascii=False)


# ── Telegram 发送通知 ──────────────────────────────────────
def send_telegram_message(bot_token: str, chat_id: str, text: str):
    """通过 Telegram Bot API 发送消息（chat_id 支持逗号分隔的多个群，逐个发送）"""
    url = f"https://api.telegram.org/bot{bot_token}/sendMessage"
    targets = [c.strip() for c in str(chat_id).split(",") if c.strip()]
    for target in targets:
        payload = {
            "chat_id": target,
            "text": text,
            "parse_mode": "Markdown",
        }
        try:
            resp = requests.post(url, json=payload, timeout=15)
            if resp.status_code != 200:
                logger.error(f"Telegram API 返回错误 ({target}): {resp.status_code} {resp.text}")
            else:
                logger.info(f"Telegram 通知已发送 ({target})")
        except Exception as e:
            logger.error(f"Telegram 通知发送失败 ({target}): {e}")


def send_lark_message(webhook_url: str, text: str):
    """
    通过飞书/Lark 自定义机器人 Webhook 发送文本消息。
    - 未配置 webhook_url 时静默跳过（Lark 播报是可选功能）
    - 发送失败仅记录日志，不影响 Telegram 主通知通道
    - 消息为纯文本（飞书 text 类型不解析 Markdown）
    """
    if not webhook_url:
        return
    payload = {"msg_type": "text", "content": {"text": text}}
    try:
        resp = requests.post(webhook_url, json=payload, timeout=15)
        try:
            data = resp.json()
            code = data.get("code", data.get("StatusCode", -1))
        except ValueError:
            code = -1
        if resp.status_code != 200 or code != 0:
            logger.error(f"Lark 通知发送失败: HTTP {resp.status_code} {resp.text[:200]}")
        else:
            logger.info("Lark 通知已发送")
    except Exception as e:
        logger.error(f"Lark 通知发送失败: {e}")


def format_app_info(app_config: dict, play_info: dict | None, app_countries: list[str] | None = None, real_package_name: str | None = None, version_change: tuple[str, str] | None = None, date_change: tuple[str, str] | None = None) -> str:
    """格式化应用信息为 Telegram 消息文本。version_change/date_change=(旧值, 新值) 时生成更新通知"""
    # 优先使用解密后的真实包名用于显示和链接
    display_pkg = real_package_name or app_config.get("package_name", "")
    note = app_config.get("note", "")
    countries_str = ""
    if app_countries:
        # 国家码转换为完整国家名称
        country_names = countries_to_names(app_countries)
        countries_str = f"\n*目标国家*: {', '.join(country_names)}"

    if play_info:
        # 上架国家也显示完整名称，不写"区"
        found_country_code = play_info.get("found_in_country", "")
        found_country_name = country_code_to_name(found_country_code) if found_country_code else ""
        country_tag = f"（{found_country_name}）" if found_country_name else ""
        # Play Store 返回的具体版本号（过滤掉 "Varies with device"）
        store_version = play_info.get("version", "")
        if version_change:
            old_ver, new_ver = version_change
            store_version_str = f"\n*商店版本*: `{old_ver}` → `{new_ver}`"
        elif date_change:
            old_date, new_date = date_change
            store_version_str = f"\n*更新日期*: `{format_display_date(old_date)}` → `{format_display_date(new_date)}`"
        else:
            store_version_str = f"\n*商店版本*: {store_version}" if store_version and store_version != "Varies with device" else ""
        headline = "🔄 *应用版本已更新上线！*" if (version_change or date_change) else f"🎉 *应用已上架{country_tag}！*"
        return (
            f"{headline}\n\n"
            f"*应用名称*: {play_info['title']}\n"
            f"*包名*: `{display_pkg}`"
            f"{store_version_str}\n"
            f"*备注*: {note}{countries_str}\n\n"
            f"[查看应用]({play_info['url']})"
        )
    else:
        return (
            f"⚠️ *应用未上架*\n\n"
            f"*包名*: `{display_pkg}`\n"
            f"*备注*: {note}{countries_str}"
        )


# ── 自动删除下架包名 ──────────────────────────────────────
def remove_package_from_github(package_name: str, config: dict, encrypt_key: str) -> bool:
    """
    应用上架后又下架时，自动从 GitHub 的 monitor_apps.json 中删除该包名。
    使用 GitHub Contents API 读取文件 → 删除对应条目 → 提交更新。
    
    package_name: 真实包名（已解密）
    encrypt_key: 加密密钥，用于匹配加密包名
    """
    gh_token = config["github"].get("token")
    gh_url = config["github"]["config_url"]

    if not gh_token:
        logger.warning("缺少 GH_TOKEN / GITHUB_TOKEN，无法自动删除下架包名（仅发送通知）")
        return False

    url_info = parse_gh_url(gh_url)
    if not url_info:
        logger.warning("无法解析 GitHub URL，跳过自动删除")
        return False

    owner = url_info["owner"]
    repo = url_info["repo"]
    branch = url_info["branch"]
    file_path = url_info["path"]
    api_base = f"https://api.github.com/repos/{owner}/{repo}/contents/{file_path}"
    headers = {
        "Authorization": f"token {gh_token}",
        "Accept": "application/vnd.github+json",
    }

    # 1. 获取当前文件内容 + SHA
    try:
        resp = requests.get(api_base, headers=headers, params={"ref": branch}, timeout=15)
        resp.raise_for_status()
        file_data = resp.json()
        sha = file_data["sha"]
        content = base64.b64decode(file_data["content"]).decode("utf-8")
        current_json = json.loads(content)
    except Exception as e:
        logger.error(f"读取 GitHub JSON 失败: {e}")
        return False

    # 2. 删除对应包名（解密后匹配真实包名）
    original_count = len(current_json.get("apps", []))
    new_apps = []
    for app in current_json.get("apps", []):
        stored_name = app.get("package_name", "")
        # 所有包名都是加密格式，解密后比较
        decrypted_name = decrypt_package_name(stored_name, encrypt_key)
        if decrypted_name != package_name:
            new_apps.append(app)
    
    current_json["apps"] = new_apps
    new_count = len(current_json["apps"])

    if new_count == original_count:
        logger.warning(f"{package_name} 不在 JSON 中，无需删除")
        return True

    # 3. 提交更新到 GitHub
    new_content = json.dumps(current_json, indent=2, ensure_ascii=False)
    encoded = base64.b64encode(new_content.encode("utf-8")).decode()

    try:
        resp = requests.put(api_base, headers=headers, json={
            "message": f"auto: remove delisted package {package_name}",
            "content": encoded,
            "sha": sha,
            "branch": branch,
        }, timeout=15)
        resp.raise_for_status()
        logger.info(f"✅ 已从 GitHub JSON 中删除下架包名 {package_name}（{original_count} → {new_count}）")
        return True
    except Exception as e:
        logger.error(f"更新 GitHub JSON 失败: {e}")
        return False


# ── 单次检查周期 ──────────────────────────────────────────
def run_check_cycle(config: dict, first_run: bool = False):
    """执行一次完整的检查周期"""
    tg = config["telegram"]
    gh = config["github"]
    mon = config["monitor"]
    encrypt_key = mon.get("encrypt_key", "")
    now = datetime.now()

    # 1. 拉取监控列表（自动解密）
    apps = fetch_monitor_list(gh["config_url"], encrypt_key=encrypt_key)
    if not apps:
        logger.warning("监控列表为空，跳过本轮")
        return

    # 2. 加载上次状态
    prev_state = load_state()
    new_state = {}

    # 3. 逐个检查（根据频率调度决定是否查询）
    packages_to_remove = []  # 收集需要从 JSON 删除的包名

    for app_cfg in apps:
        pkg = app_cfg.get("package_name")
        # package_name 必填，缺少时跳过
        if not pkg:
            logger.error(f"⚠️ 条目缺少必填字段 package_name，跳过: {app_cfg}")
            continue
        real_pkg = app_cfg.get("package_name_decrypted", pkg)  # 解密后的真实包名
        
        # 每个应用必须指定 countries，否则跳过
        app_countries = app_cfg.get("countries")
        if not app_countries or len(app_countries) == 0:
            logger.warning(f"⚠️ {real_pkg} 未配置 countries 字段，跳过检查（请在 monitor_apps.json 中指定上架目标国家）")
            # 保留之前的状态
            if real_pkg in prev_state:
                new_state[real_pkg] = prev_state[real_pkg]
            continue

        # 根据提交类型和频率调度判断是否应该查询
        should_check, reason = should_check_app(app_cfg, prev_state, now)
        if not should_check:
            logger.info(f"⏭️ {real_pkg}: {reason}")
            if real_pkg in prev_state:
                new_state[real_pkg] = prev_state[real_pkg]
            else:
                # 新应用首次出现：立即记录 first_seen_time，下轮开始走 12h 延迟
                # live 置为 None（占位，尚未真正查询过），避免后续误判为"状态变化"触发假通知
                new_state[real_pkg] = {
                    "live": None,
                    "last_checked": "",
                    "first_seen_time": datetime.now().isoformat(),
                    "placeholder_reason": "new",  # 新应用初始化占位
                }
            continue

        logger.info(f"检查: {real_pkg} | 目标国家: {','.join(countries_to_names(app_countries))}")

        prev = prev_state.get(real_pkg)

        play_info = check_play_store(pkg, app_countries, real_package_name=real_pkg)
        is_live = play_info is not None

        # 商店实际版本号（用于检测已上架应用的版本更新）
        store_version = (play_info or {}).get("version", "")
        if store_version == "Varies with device":
            store_version = ""
        # 抓取抖动拿到空版本时保留上次记录，避免把已知版本号清空导致后续漏报
        if not store_version and prev and prev.get("store_version"):
            store_version = prev["store_version"]

        # 商店页面更新日期（Varies with device 应用无法用版本号检测时的备用信号）
        updated_date = (play_info or {}).get("updated_date", "")
        if not updated_date and prev and prev.get("updated_date"):
            updated_date = prev["updated_date"]

        # 一次性基线重置：把被日期倒退误报污染的包基线写回查证过的真实日期，静默不通知
        note = app_cfg.get("note", "")
        reset_date = next((d for prefix, d in BASELINE_RESET_ONCE.items()
                           if note == prefix or note.startswith(prefix + "/")), None)
        if reset_date and is_live and prev and prev.get("baseline_reset_version") != BASELINE_RESET_VERSION:
            logger.info(f"{real_pkg}: 一次性基线重置 {updated_date} → {reset_date}（静默，不通知）")
            new_state[real_pkg] = {
                "live": is_live,
                "last_checked": datetime.now().isoformat(),
                "store_version": "",
                "updated_date": reset_date,
                "baseline_reset_version": BASELINE_RESET_VERSION,
            }
            if prev.get("first_seen_time"):
                new_state[real_pkg]["first_seen_time"] = prev["first_seen_time"]
            continue

        new_state[real_pkg] = {
            "live": is_live,
            "last_checked": datetime.now().isoformat(),
            "store_version": store_version,
            "updated_date": updated_date,
        }
        # 保留一次性重置标记，避免下一轮重复重置
        if prev and prev.get("baseline_reset_version"):
            new_state[real_pkg]["baseline_reset_version"] = prev["baseline_reset_version"]

        # 首次出现的应用：记录 first_seen_time（用于 12h 延迟计算）
        if prev is None:
            new_state[real_pkg]["first_seen_time"] = datetime.now().isoformat()
        elif prev.get("first_seen_time"):
            # 已有应用，保留原有的 first_seen_time（12h 冷却只对首次纳入监控生效）
            new_state[real_pkg]["first_seen_time"] = prev["first_seen_time"]
        if prev is None and first_run:
            logger.info(f"首次检查 {real_pkg}: {'已上架' if is_live else '未上架'}")
            msg = format_app_info(app_cfg, play_info, app_countries, real_package_name=real_pkg)
            send_telegram_message(tg["bot_token"], tg["chat_id"], msg)
        elif prev is None and not first_run:
            # 新应用首次出现：静默记录状态，不发送通知
            # 避免已上架应用被当作"新增上架"重复通知
            logger.info(f"新增监控 {real_pkg}: {'已上架' if is_live else '未上架'}（静默记录，不发送通知）")
        elif prev.get("live") is None:
            # 占位状态的首次真实检查
            if prev.get("placeholder_reason") == "new" and is_live:
                # 新应用初始化占位：首次真实检查发现已上架 → 这是真正的首次上架，发通知
                # （缓存丢失重建的占位不带 new 标记，继续静默以防假通知）
                logger.info(f"🎉 {real_pkg} 首次真实检查发现已上架，发送上架通知")
                msg = format_app_info(app_cfg, play_info, app_countries, real_package_name=real_pkg)
                send_telegram_message(tg["bot_token"], tg["chat_id"], msg)
            else:
                # 缓存丢失重建的占位（或未上架）→ 静默记录，绝不发假"新上架"通知
                logger.info(f"{real_pkg}: 首次真实检查（{'已上架' if is_live else '未上架'}），占位状态不计为变化，不发送通知")
        elif prev.get("live") is False and is_live:
            logger.info(f"🎉 {real_pkg} 新上架！")
            msg = format_app_info(app_cfg, play_info, app_countries, real_package_name=real_pkg)
            send_telegram_message(tg["bot_token"], tg["chat_id"], msg)
        elif prev.get("live") is True and is_live:
            # 仍在架：检测更新。优先用具体版本号；Varies with device 时改用商店更新日期
            use_date = not store_version
            signal_field = "updated_date" if use_date else "store_version"
            pending_field = "pending_date" if use_date else "pending_version"
            cur = updated_date if use_date else store_version
            old = prev.get(signal_field, "")
            if not cur:
                # 无任何可用信号（版本号与更新日期都拿不到）→ 跳过检测
                logger.info(f"{real_pkg}: 无可用更新信号（版本号/更新日期均缺失），跳过更新检测")
            elif not old:
                # 历史 state 无该信号记录 → 仅记录基线，不通知（避免升级时全员误报）
                logger.info(f"{real_pkg}: 首次记录{signal_field} {cur}，作为更新检测基线")
            elif cur == old:
                # 信号未变，清除待确认缓存
                if prev.get(pending_field):
                    logger.info(f"{real_pkg}: {signal_field} {cur} 恢复稳定，清除待确认")
                new_state[real_pkg][pending_field] = ""
            elif use_date and not is_date_newer(cur, old):
                # 更新日期倒退（如 2026-12-16 → 2026-12-15）：几乎都是 CDN 缓存/抓取抖动拿到旧页面
                # 不通知，且保留较新的基线，避免下一轮抓到正确日期时反向误报一次更新
                logger.info(f"{real_pkg}: 更新日期倒退 {old} → {cur}，视为抓取抖动，忽略并保留基线")
                new_state[real_pkg][signal_field] = old
                new_state[real_pkg][pending_field] = ""
            elif prev.get(pending_field) == cur:
                # 连续两次查到同一新值 → 确认更新上线，发通知
                logger.info(f"🔄 {real_pkg} 更新确认: {old} → {cur}（{signal_field}）")
                change_kwargs = {"date_change": (old, cur)} if use_date else {"version_change": (old, cur)}
                msg = format_app_info(app_cfg, play_info, app_countries, real_package_name=real_pkg, **change_kwargs)
                send_telegram_message(tg["bot_token"], tg["chat_id"], msg)
                new_state[real_pkg][pending_field] = ""
            else:
                # 首次观察到新值 → 记录待确认，下一轮查到同一值才通知（防抖动）
                # 基线暂不更新，保持 old，否则下一轮无法再对比出变化
                logger.info(f"{real_pkg}: 疑似更新 {old} → {cur}（{signal_field}），等待下次确认")
                new_state[real_pkg][signal_field] = old
                new_state[real_pkg][pending_field] = cur
        elif prev.get("live") and not is_live:
            # 从上架 → 下架：发送通知 + 自动从 JSON 删除
            logger.warning(f"🚨 {real_pkg} 已下架，将从监控列表中自动删除")
            msg = (
                f"🚨 *应用已下架，自动移除监控*\n\n"
                f"*包名*: `{real_pkg}`\n"
                f"*备注*: {app_cfg.get('note', '')}"
            )
            send_telegram_message(tg["bot_token"], tg["chat_id"], msg)
            # Lark 同步播报（纯文本，固定含"下架"关键词，匹配机器人安全校验；未配置时静默跳过）
            lark_msg = (
                f"🚨 应用已下架，自动移除监控\n\n"
                f"包名: {real_pkg}\n"
                f"备注: {app_cfg.get('note', '')}"
            )
            send_lark_message(config.get("lark", {}).get("webhook_url", ""), lark_msg)
            packages_to_remove.append(real_pkg)
            # 下架的包名不再保留状态
            del new_state[real_pkg]
        else:
            logger.info(f"{real_pkg}: 状态无变化 ({'已上架' if is_live else '未上架'})")

        time.sleep(1)

    # 4. 自动删除下架包名
    for pkg in packages_to_remove:
        removed = remove_package_from_github(pkg, config, encrypt_key=encrypt_key)
        if not removed:
            logger.warning(f"无法自动删除 {pkg}，下次运行时仍会检查")

    # 5. 保存新状态
    save_state(new_state)


# ── 主入口 ──────────────────────────────────────────────────
def main():
    parser = argparse.ArgumentParser(description="Google Play Store 上架监控 + Telegram 提醒机器人")
    parser.add_argument("--daemon", action="store_true", help="持续运行模式（本地服务器）")
    parser.add_argument("--first-run", action="store_true", help="首次运行，通知所有应用当前状态")
    args = parser.parse_args()

    config = load_config()

    if args.daemon:
        interval = config["monitor"].get("check_interval_minutes", 10) * 60
        logger.info("=" * 50)
        logger.info("本地持续运行模式启动")
        logger.info(f"检查间隔: {interval // 60} 分钟 | 查询国家从各应用配置获取")
        logger.info("=" * 50)

        tg = config["telegram"]
        send_telegram_message(
            tg["bot_token"], tg["chat_id"],
            "🟢 *Play Store 监控机器人已启动（本地模式）*\n\n将定期检查应用上架状态，变化时即时通知。上架后下架的包名会自动从列表删除。"
        )

        first = True
        while True:
            try:
                run_check_cycle(config, first_run=first)
                first = False
                logger.info(f"本轮检查完成，等待 {interval // 60} 分钟后再次检查...")
                time.sleep(interval)
            except KeyboardInterrupt:
                logger.info("手动停止，退出")
                send_telegram_message(tg["bot_token"], tg["chat_id"], "🔴 *监控机器人已停止*")
                break
            except Exception as e:
                logger.error(f"主循环异常: {e}")
                time.sleep(30)
    else:
        logger.info("=" * 50)
        logger.info("Actions 单次运行模式")
        logger.info("=" * 50)
        run_check_cycle(config, first_run=args.first_run)
        logger.info("单次检查完成，退出")


if __name__ == "__main__":
    main()
