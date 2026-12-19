#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
amazon_monitor.py — 亚马逊商品评分/评论数每日监控

每天定时由 TRAE 定时任务触发，完整流程：
  1. 读取飞书表格全部工作表 A 列的 ASIN（行号映射）
  2. 抓取亚马逊美国站商品页 https://www.amazon.com/dp/{ASIN}
     - 相邻请求随机间隔 1.3~3.0 秒，UA 池轮换，Session 保持 Cookie
     - 失败重试最多 3 次（退避 5/10/15 秒 + 随机抖动）
     - 拦截页（验证码/软拦截/无 productTitle）快速失败，不做 3 次空转重试
     - 连续 6 个页面被拦截即熔断中止，避免整列写入“抓取失败”污染数据
  3. 结果写回同一表格：每个商品一行、每天一列（最新日期插在 B 列，历史保留）
     单元格格式沿用现有约定："4.8 (97)"；无评分写 "-"；最终失败写 "抓取失败"
     每抓 20 个 ASIN 分批写回一次，前台超时被 kill 也不会丢失已抓数据
  4. 数据写回后，把当天与前一天对比，值不一致的当天单元格标黄（#FFFF00）
  5. stdout 输出运行摘要，退出码 0=正常结束（允许部分商品失败），2=致命错误，
     3=疑似反爬熔断中止（未写入的 ASIN 保持空列，换 IP 后重跑可覆盖补齐）

用法：
  python3 amazon_monitor.py            # 正常运行（抓取 + 写回 + 差异标黄）
  python3 amazon_monitor.py --dry-run  # 抓取并打印结果，不写回/不标黄
  python3 amazon_monitor.py --limit N  # 只处理前 N 个去重后的 ASIN（调试）
  python3 amazon_monitor.py --url <表> # 覆盖目标飞书表格 URL（如测试副本表）

依赖：httpx（pip install httpx）、lark-cli（已登录飞书用户身份）
网络：自动遵循环境变量 HTTP_PROXY / HTTPS_PROXY（httpx trust_env）
"""

import base64
import csv
import hashlib
import hmac
import io
import json
import os
import random
import re
import shutil
import subprocess
import sys
import time
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Optional
from zoneinfo import ZoneInfo

try:
    import httpx
except ModuleNotFoundError:
    print("未找到 httpx，正在自动安装...", file=sys.stderr, flush=True)
    subprocess.run([sys.executable, "-m", "pip", "install", "--quiet", "httpx"],
                   check=True)
    import httpx

try:
    import curl_cffi
except ModuleNotFoundError:
    print("未找到 curl_cffi，正在自动安装...", file=sys.stderr, flush=True)
    subprocess.run([sys.executable, "-m", "pip", "install", "--quiet", "curl_cffi"],
                   check=True)
    import curl_cffi

from fetching import ScraplingBackend, HttpxBackend, OmkarAmazonBackend, ChainBackend, BaseBackend

# ============================== 配置区 ==============================

# 默认监控的飞书表格列表（支持多表格同时监控）
DEFAULT_SPREADSHEET_URLS = [
    "https://tcn4m7idpero.feishu.cn/sheets/HpK9swqZwhiCKztODP3c17twn4f",  # 亚马逊商品监控 (原表)
    "https://tcn4m7idpero.feishu.cn/wiki/RgIGw13hkiI2PnkcYOTcXtbqnWe?from=from_copylink&sheet=6Eetm5",  # 亚马逊商品评论监控-永强 (新表)
]
SPREADSHEET_URL = DEFAULT_SPREADSHEET_URLS[0]

# 飞书群自定义机器人 Webhook 与签名密钥（支持环境变量覆盖）
FEISHU_WEBHOOK_URL = os.environ.get(
    "FEISHU_WEBHOOK_URL",
    "https://open.feishu.cn/open-apis/bot/v2/hook/5e3dbf64-c588-453f-86d2-7ca793ea6eb7"
)
FEISHU_WEBHOOK_SECRET = os.environ.get(
    "FEISHU_WEBHOOK_SECRET",
    "BL8oft38Dri2Sb2zoDsQ"
)

# 当前实际使用的表格 URL；默认生产表，也可用 --url 覆盖（用于测试副本表）
_ACTIVE_URL = SPREADSHEET_URL

AMAZON_DP_URL = "https://www.amazon.com/dp/{asin}"

REQUEST_INTERVAL_MIN = 1.3      # 相邻商品请求最小间隔（秒）
REQUEST_INTERVAL_MAX = 3.0      # 相邻商品请求最大间隔（秒）
UA_VERIFY_INTERVAL_MIN = 6.0    # 空页面疑似反爬时，换 UA 重试前的更慢间隔（降低频率）
UA_VERIFY_INTERVAL_MAX = 10.0
MAX_RETRIES = 3                 # 单链接最大尝试次数
RETRY_BACKOFF = [5, 10, 15]     # 第 1/2/3 次重试前的退避秒数（另加 0~2 秒抖动）
REQUEST_TIMEOUT = 25            # 单次 HTTP 超时（秒）
SUMMARY_WINDOW = 20000          # 主评分摘要区解析窗口（#averageCustomerReviews 之后字符数）

BLOCK_ABORT_THRESHOLD = 6       # 连续 N 个页面被拦截即判定为整体反爬，立即中止任务
MIN_PAGE_LEN = 5000             # 页面 HTML 过短视为异常页（正常商品页远大于此）

TZ = ZoneInfo("Asia/Shanghai")
TODAY = datetime.now(TZ).strftime("%Y-%m-%d")

FAIL_TEXT = "抓取失败"
NO_RATING_TEXT = "-"

USER_AGENTS = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/127.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36 Edg/126.0.0.0",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.5 Safari/605.1.15",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:129.0) Gecko/20100101 Firefox/129.0",
]

LARK_ENV = {
    **os.environ,
    "LARKSUITE_CLI_NO_UPDATE_NOTIFIER": "1",
    "LARKSUITE_CLI_NO_SKILLS_NOTIFIER": "1",
}

# ============================== 解析正则 ==============================

RATING_RE = re.compile(r'id="acrPopover"[^>]*title="([0-9.]+) out of 5 stars"')
RATING_RE_FALLBACK = re.compile(r'([0-9]\.[0-9]) out of 5 stars')
REVIEWS_RES = [
    # 旧版：acrCustomerReviewText 文本 "(83)"
    re.compile(r'id="acrCustomerReviewText"[^>]*>\s*\(?([\d,]+)\)?\s*<'),
    # 旧版：acrCustomerReviewText 的 aria-label="83 Reviews"
    re.compile(r'id="acrCustomerReviewText"[^>]*aria-label="([\d,]+)', re.I),
    # 旧版：通用 aria-label="N Reviews/Ratings"
    re.compile(r'aria-label="([\d,]+)\s+(?:Reviews?|ratings?)"', re.I),
    # 新版：aria-label/文本 "4.2 out of 5 stars, 216 ratings"（主区限定）
    re.compile(r'out of 5 stars[,:\s]*([\d,]+)\s+ratings?', re.I),
    # 新版：文本 "N global ratings"
    re.compile(r'([\d,]+)\s+global ratings', re.I),
]
# 新版页面懒加载标记：评分摘要由前端 AJAX 渲染，服务端 HTML 无评分/评论数
LAZY_REVIEWS_RE = re.compile(r'lazyWidgetLoaderUrl|data-lazy-widget-triggered="false"')
# 新版页面直方图百分比（判断商品是否真的有评分）
HISTOGRAM_PCT_RE = re.compile(r'([\d.]+)\s*percent of reviews have', re.I)
CAPTCHA_RE = re.compile(
    r'(Enter the characters you see below|Type the characters you see in this image'
    r'|Robot Check|validateCaptcha|are not a robot)', re.I)
# 亚马逊软拦截/异常页特征（HTTP 200 但无 productTitle 的常见封锁页）
BLOCK_RE = re.compile(
    r'(Sorry! Something went wrong'
    r'|api-services-support@amazon\.com'
    r'|To discuss automated access to Amazon data'
    r'|automated access to our (?:site|data)'
    r'|Request could not be satisfied'
    r'|Bot Verification'
    r'|we just need to make sure you.re not a robot'
    r'|Service Unavailable)', re.I)
PRODUCT_TITLE_RE = re.compile(r'id="productTitle"')
DATE_PREFIX_RE = re.compile(r'^\s*(\d{4}[-/.]\d{1,2}[-/.]\d{1,2})')


def normalize_date(d_str: str) -> Optional[str]:
    """将 YYYY-MM-DD, YYYY/MM/DD, YYYY.M.D 等格式归一化为 YYYY-MM-DD。"""
    if not d_str:
        return None
    m = DATE_PREFIX_RE.match(d_str)
    if not m:
        return None
    raw = m.group(1)
    parts = re.split(r'[-/.]', raw)
    if len(parts) == 3:
        try:
            y, m_val, d_val = int(parts[0]), int(parts[1]), int(parts[2])
            return f"{y:04d}-{m_val:02d}-{d_val:02d}"
        except ValueError:
            return None
    return None

# ============================== 数据结构 ==============================


@dataclass
class WorkbookTarget:
    url: str
    title: str = ""
    infos: list = field(default_factory=list)
    today_cols: dict = field(default_factory=dict)


@dataclass
class SheetInfo:
    name: str
    header: list = field(default_factory=list)          # 第 1 行表头
    asin_rows: dict = field(default_factory=dict)       # asin -> 行号
    today_col_idx: Optional[int] = None                 # 今日列 0 基列号（无则 None）
    url: str = ""                                       # 所属工作簿 URL


@dataclass
class ScrapeResult:
    asin: str
    status: str                          # "ok" | "no_rating" | "blocked" | "failed"
    rating: Optional[str] = None
    reviews: Optional[str] = None
    attempts: int = 0
    error: str = ""

    def cell_text(self) -> str:
        if self.status == "ok":
            return f"{self.rating} ({self.reviews})"
        if self.status == "no_rating":
            return NO_RATING_TEXT
        return FAIL_TEXT


class FatalError(Exception):
    pass

# ============================== 飞书读写 ==============================


def lark(args, url=None):
    """调用 lark-cli sheets 子命令，返回 data 字段；失败抛 FatalError。"""
    target_url = url or _ACTIVE_URL
    cmd = ["lark-cli", "sheets", *args, "--url", target_url]
    try:
        p = subprocess.run(cmd, capture_output=True, text=True,
                           env=LARK_ENV, timeout=180)
    except FileNotFoundError:
        raise FatalError("未找到 lark-cli，请确认已安装并在 PATH 中")
    except subprocess.TimeoutExpired:
        raise FatalError(f"lark-cli 调用超时: {' '.join(args)}")
    if p.returncode != 0:
        raise FatalError(f"lark-cli 失败 [{' '.join(args)}]: {p.stderr.strip()[:400]}")
    try:
        env = json.loads(p.stdout)
    except json.JSONDecodeError:
        raise FatalError(f"lark-cli 输出无法解析: {p.stdout[:300]}")
    if not env.get("ok"):
        raise FatalError(f"lark-cli 返回错误: {json.dumps(env.get('error'), ensure_ascii=False)[:400]}")
    return env.get("data", {})


def col_letter(idx0):
    """0 基列号 -> A1 列字母（0->A, 26->AA）。"""
    s, n = "", idx0 + 1
    while n:
        n, r = divmod(n - 1, 26)
        s = chr(65 + r) + s
    return s


def read_sheet_rows(sheet_name, url=None):
    """读取整个工作表，返回 {行号: [单元格字符串, ...]}。"""
    data = lark(["+csv-get", "--sheet-name", sheet_name], url=url)
    rows = {}
    for line in data.get("annotated_csv", "").splitlines():
        m = re.match(r"^\[row=(\d+)\]\s?(.*)$", line)
        if not m:
            continue
        rownum = int(m.group(1))
        body = m.group(2)
        cells = next(csv.reader(io.StringIO(body))) if body.strip() else []
        rows[rownum] = [c.strip() for c in cells]
    return rows


def analyze_sheet(name, url=None):
    """读取一个工作表，提取表头、ASIN 行号映射、今日列位置。"""
    rows = read_sheet_rows(name, url=url)
    header = rows.get(1, [])
    asin_rows = {}
    for rn in sorted(rows):
        if rn == 1:
            continue
        cells = rows[rn]
        if cells and cells[0]:
            asin_rows.setdefault(cells[0], rn)
    today_col_idx = None
    for i, h in enumerate(header):
        norm_h = normalize_date(h)
        if norm_h == TODAY:
            today_col_idx = i
            break
    return SheetInfo(name=name, header=header, asin_rows=asin_rows,
                     today_col_idx=today_col_idx, url=url or _ACTIVE_URL)


def ensure_today_column(info, dry_run):
    """返回今日列的 A1 字母；不存在则在 B 列插入新列并写表头。"""
    if info.today_col_idx is not None:
        return col_letter(info.today_col_idx), False
    if not dry_run:
        lark(["+dim-insert", "--sheet-name", info.name,
              "--position", "B", "--count", "1"], url=info.url)
        lark(["+cells-set", "--sheet-name", info.name,
              "--range", "B1", "--cells", json.dumps([[{"value": TODAY}]])], url=info.url)
    return "B", True


def write_results(info, col, results, dry_run, only_success=False):
    """把抓取结果批量写入指定列。返回写入条数。

    only_success=True 时只写 ok/no_rating，跳过 blocked/failed
    （用于反爬熔断时避免把整列写成“抓取失败”污染数据）。
    """
    writes = []
    for asin, rn in info.asin_rows.items():
        res = results.get(asin)
        if res is None:
            continue
        if only_success and res.status not in ("ok", "no_rating"):
            continue
        writes.append({"sheet_name": info.name, "range": f"{col}{rn}",
                       "cells": [[{"value": res.cell_text()}]]})
    if dry_run:
        return len(writes)
    for i in range(0, len(writes), 90):   # --writes 单次上限 100 条
        chunk = writes[i:i + 90]
        lark(["+cells-set", "--writes", json.dumps(chunk, ensure_ascii=False)], url=info.url)
    return len(writes)


def compare_and_highlight(sheet_name, dry_run, url=None):
    """对比当天与前一天的单元格值，不一致时把当天单元格标黄。

    返回 (标黄数, 描述)。以表头中的日期为准定位今日列与前一日列，
    仅当两个对应的单元格当前都有值且值不同才标黄（空值/新 ASIN 不标）。
    """
    rows = read_sheet_rows(sheet_name, url=url)
    header = rows.get(1, [])
    yday = (datetime.now(TZ) - timedelta(days=1)).strftime("%Y-%m-%d")

    def find_date_col(target):
        for i, h in enumerate(header):
            norm_h = normalize_date(h)
            if norm_h == target:
                return i
        return None

    today_col = find_date_col(TODAY)
    yday_col = find_date_col(yday)
    if today_col is None or yday_col is None:
        return 0, f"对比跳过（今日列={today_col is not None}，前一日列={yday_col is not None}）"

    diff_cells = []
    for rn in sorted(rows):
        if rn == 1:
            continue
        cells = rows[rn]
        if len(cells) <= today_col or len(cells) <= yday_col:
            continue
        t, y = cells[today_col], cells[yday_col]
        if t and y and t != y:
            diff_cells.append(f"{col_letter(today_col)}{rn}")

    if diff_cells and not dry_run:
        for rng in diff_cells:
            lark(["+cells-set-style", "--sheet-name", sheet_name,
                  "--range", rng, "--background-color", "#FFFF00"], url=url)
    action = "将标黄" if dry_run else "已标黄"
    return len(diff_cells), f"对比前一日完成：{len(diff_cells)} 处不一致{action}"


def send_feishu_notification(title: str, elements: list, template: str = "blue",
                             webhook_url: Optional[str] = None,
                             secret: Optional[str] = None):
    """通过飞书自定义机器人 Webhook 发送卡片消息（支持签名校验）。"""
    url = webhook_url or FEISHU_WEBHOOK_URL
    sec = secret or FEISHU_WEBHOOK_SECRET
    if not url:
        return

    payload = {
        "msg_type": "interactive",
        "card": {
            "header": {
                "template": template,
                "title": {"content": title, "tag": "plain_text"}
            },
            "elements": elements
        }
    }

    if sec:
        timestamp = str(int(time.time()))
        string_to_sign = f"{timestamp}\n{sec}"
        hmac_code = hmac.new(string_to_sign.encode("utf-8"), digestmod=hashlib.sha256).digest()
        sign = base64.b64encode(hmac_code).decode("utf-8")
        payload["timestamp"] = timestamp
        payload["sign"] = sign

    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        headers={"Content-Type": "application/json; charset=utf-8"},
        method="POST"
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            resp_body = resp.read().decode("utf-8")
            res_json = json.loads(resp_body)
            if res_json.get("code") != 0 and res_json.get("StatusCode") != 0:
                print(f"[飞书通知告警] 推送返回异常: {resp_body}", file=sys.stderr, flush=True)
            else:
                print("[飞书通知] 监控日报已成功推送至飞书群机器人", flush=True)
    except Exception as e:
        print(f"[飞书通知失败] 发送异常: {e}", file=sys.stderr, flush=True)


def list_sheet_names(url=None):
    """列出工作簿中全部工作表名（读取所有工作表 A 列 ASIN）。"""
    data = lark(["+workbook-info"], url=url)
    names = [s["sheet_name"] for s in data.get("sheets", [])]
    if not names:
        raise FatalError("工作簿中没有工作表")
    title = data.get("title", "未命名表格")
    return names, title

# ============================== 亚马逊抓取 ==============================


def parse_product_page(html):
    """从商品页 HTML 提取 (评分, 评论数, 懒加载标记, 是否有评分直方图)。

    只在主商品评分摘要区（#averageCustomerReviews / #productTitle 附近的
    SUMMARY_WINDOW 窗口内）解析，避免把页面后方“相关商品/推荐位”卡片的
    评分、评论数误当作主商品数据。
    """
    m = PRODUCT_TITLE_RE.search(html)
    title_pos = m.start() if m else None
    avg = re.search(r'id="averageCustomerReviews"', html)
    anchor = avg.start() if avg else title_pos

    if anchor is not None:
        window = html[anchor:anchor + SUMMARY_WINDOW]
    else:
        window = html  # 无标题/摘要锚点时退化为全页（极少见）

    rating = None
    m = RATING_RE.search(window)
    if not m:
        m = RATING_RE_FALLBACK.search(window)
    if m:
        rating = m.group(1)

    reviews = None
    for rx in REVIEWS_RES:
        mr = rx.search(window)
        if mr:
            reviews = mr.group(1).replace(",", "")
            break

    # 新版页面懒加载：评分摘要由前端 AJAX 渲染，服务端 HTML 无评分/评论数
    lazy = LAZY_REVIEWS_RE.search(html) is not None
    # 直方图百分比：全部为 0% 说明商品确实没有评分（有评分则存在非零百分比）
    hist_pcts = [float(x) for x in HISTOGRAM_PCT_RE.findall(html)]
    has_ratings = any(p > 0 for p in hist_pcts) if hist_pcts else False
    return rating, reviews, lazy, has_ratings


def build_backend(backend_type: str = "omkar", proxy: Optional[str] = None) -> BaseBackend:
    """根据配置创建抓取后端"""
    if backend_type == "omkar":
        return OmkarAmazonBackend(timeout=REQUEST_TIMEOUT, proxy=proxy)
    elif backend_type == "scrapling":
        return ScraplingBackend(timeout=REQUEST_TIMEOUT, proxy=proxy)
    elif backend_type == "httpx":
        return HttpxBackend(user_agents=USER_AGENTS, timeout=REQUEST_TIMEOUT, proxy=proxy)
    elif backend_type == "chain":
        o = OmkarAmazonBackend(timeout=REQUEST_TIMEOUT, proxy=proxy)
        s = ScraplingBackend(timeout=REQUEST_TIMEOUT, proxy=proxy)
        h = HttpxBackend(user_agents=USER_AGENTS, timeout=REQUEST_TIMEOUT, proxy=proxy)
        return ChainBackend([o, s, h])
    else:
        raise ValueError(f"未知的后端类型: {backend_type}")


def fetch_product(backend: BaseBackend, asin: str) -> ScrapeResult:
    """抓取单个 ASIN，含重试与反爬验证。返回 ScrapeResult。"""
    url = AMAZON_DP_URL.format(asin=asin)

    def _get():
        return backend.get(url)

    def _verify_anti_bot(attempt):
        """疑似反爬时：放慢频率 + 换指纹重新抓一次"""
        time.sleep(random.uniform(UA_VERIFY_INTERVAL_MIN, UA_VERIFY_INTERVAL_MAX))
        try:
            resp = backend.get(url)
        except Exception:
            return None
        if resp.status != 200 or CAPTCHA_RE.search(resp.text):
            return None
        rating, reviews, lazy, has_ratings = parse_product_page(resp.text)
        if rating and reviews and reviews != "0":
            return ScrapeResult(asin, "ok", rating, reviews, attempts=attempt,
                                error=f"疑似反爬：换指纹重试后成功 [{resp.fingerprint}]")
        return None

    last_err = ""
    for attempt in range(1, MAX_RETRIES + 1):
        try:
            resp = _get()
            code = resp.status
            if code == 404:
                return ScrapeResult(asin, "failed", attempts=attempt,
                                    error="404 商品页不存在/已下架")
            if code == 0:
                last_err = resp.error or "网络请求失败"
            elif code != 200:
                last_err = f"HTTP {code}"
            elif "validateCaptcha" in str(resp.url) or CAPTCHA_RE.search(resp.text):
                # 验证码页：尝试换指纹再跑一次，若仍是验证码则快速失败
                if attempt == 1:
                    vr = _verify_anti_bot(attempt)
                    if vr is not None:
                        return vr
                return ScrapeResult(asin, "blocked", attempts=attempt,
                                    error="命中验证码页")
            elif BLOCK_RE.search(resp.text) or len(resp.text) < MIN_PAGE_LEN:
                # 软拦截页/异常短页（如 2.9KB 空壳页）：换指纹重试一次
                if attempt == 1:
                    vr = _verify_anti_bot(attempt)
                    if vr is not None:
                        return vr
                return ScrapeResult(asin, "blocked", attempts=attempt,
                                    error="疑似反爬拦截（软拦截页/页面过短）")
            else:
                rating, reviews, lazy, has_ratings = parse_product_page(resp.text)
                if rating and reviews and reviews != "0":
                    return ScrapeResult(asin, "ok", rating, reviews,
                                        attempts=attempt)
                if PRODUCT_TITLE_RE.search(resp.text):
                    if rating is None or reviews is None or reviews == "0":
                        if has_ratings:
                            # 直方图显示有评分但解析不到：可能反爬，换指纹重试验证
                            vr = _verify_anti_bot(attempt)
                            if vr is not None:
                                return vr
                            return ScrapeResult(asin, "no_rating", attempts=attempt,
                                                error="懒加载/疑似反爬，换指纹后仍无数据")
                        # 直方图缺失或全为 0%：商品确实没有评分/评论，直接判无评分
                        return ScrapeResult(asin, "no_rating", attempts=attempt)
                    last_err = "页面解析不完整（缺评分或评论数元素）"
                else:
                    # 无 productTitle：换指纹重试一次，仍无则判定为拦截页并立即返回（不重试），
                    # 由主流程的连续拦截熔断机制整体中止，避免空转 60+ 分钟
                    if attempt == 1:
                        vr = _verify_anti_bot(attempt)
                        if vr is not None:
                            return vr
                    return ScrapeResult(asin, "blocked", attempts=attempt,
                                        error="未找到商品标题（productTitle），疑似反爬拦截")
        except Exception as e:                      # 超时/连接错误等
            last_err = f"{type(e).__name__}: {e}"
        if attempt < MAX_RETRIES:
            time.sleep(RETRY_BACKOFF[attempt - 1] + random.uniform(0, 2))
    return ScrapeResult(asin, "failed", attempts=MAX_RETRIES, error=last_err)

# ============================== 主流程 ==============================


def main():
    global _ACTIVE_URL
    dry_run = "--dry-run" in sys.argv
    limit = None
    if "--limit" in sys.argv:
        i = sys.argv.index("--limit")
        limit = int(sys.argv[i + 1])
    if "--url" in sys.argv:
        i = sys.argv.index("--url")
        _ACTIVE_URL = sys.argv[i + 1]
        print(f"使用指定表格: {_ACTIVE_URL}", flush=True)

    backend_type = "omkar"
    if "--backend" in sys.argv:
        i = sys.argv.index("--backend")
        backend_type = sys.argv[i + 1]

    proxy_arg = None
    if "--proxy" in sys.argv:
        i = sys.argv.index("--proxy")
        proxy_arg = sys.argv[i + 1]

    if shutil.which("lark-cli") is None:
        raise FatalError("未找到 lark-cli，请确认已安装并在 PATH 中")

    started = time.time()
    print(f"[{TODAY}] 亚马逊商品监控开始{'（dry-run，不写回）' if dry_run else ''} [后端: {backend_type}]",
          flush=True)

    # 1. 确定监控表格目标列表
    target_urls = [_ACTIVE_URL] if "--url" in sys.argv else DEFAULT_SPREADSHEET_URLS

    workbooks = []
    all_infos = []
    all_asins = []

    print(f"待监控工作簿数量: {len(target_urls)}", flush=True)
    for t_url in target_urls:
        sheet_names, title = list_sheet_names(url=t_url)
        print(f"\n📂 工作簿「{title}」({t_url}):", flush=True)
        print(f"   包含工作表: {sheet_names}", flush=True)
        wb_infos = [analyze_sheet(n, url=t_url) for n in sheet_names]
        wb_today_cols = {}
        for info in wb_infos:
            col_desc = (f"已存在今日列 {col_letter(info.today_col_idx)}"
                        if info.today_col_idx is not None else "无今日列，将插入 B 列")
            print(f"   工作表「{info.name}」: {len(info.asin_rows)} 个 ASIN，{col_desc}",
                  flush=True)
            col, inserted = ensure_today_column(info, dry_run)
            wb_today_cols[info.name] = col
            if not dry_run:
                c_desc = f"{col} 列（新插入）" if inserted else f"{col} 列"
                print(f"   工作表「{info.name}」: 今日列 {c_desc} 已就绪", flush=True)
            for asin in info.asin_rows:
                if asin not in all_asins:
                    all_asins.append(asin)
            all_infos.append(info)
        workbooks.append(WorkbookTarget(url=t_url, title=title, infos=wb_infos, today_cols=wb_today_cols))

    if limit:
        all_asins = all_asins[:limit]
    print(f"\n去重后总计待抓取 ASIN: {len(all_asins)} 个", flush=True)

    # 2. 分批抓取 + 分批写回：每 BATCH_SIZE 个写回一次，防止前台超时被 kill
    #    跨工作簿写回已抓取的 ASIN
    BATCH_SIZE = 20
    results = {}
    batch = {}
    consecutive_blocked = 0
    blocked_systemic = False
    backend = build_backend(backend_type=backend_type, proxy=proxy_arg)

    def flush(batch_results, only_success=False):
        """把一批结果写回所有工作簿的对应工作表；批次为空则跳过。"""
        if not batch_results:
            return
        for wb in workbooks:
            for info in wb.infos:
                write_results(info, wb.today_cols[info.name], batch_results,
                              dry_run, only_success=only_success)

    try:
        for i, asin in enumerate(all_asins):
            res = fetch_product(backend, asin)
            results[asin] = res
            batch[asin] = res
            if res.status == "blocked":
                consecutive_blocked += 1
            else:
                consecutive_blocked = 0

            if res.status == "ok":
                detail = res.cell_text()
            elif res.status == "no_rating":
                detail = "无评分"
            elif res.status == "blocked":
                detail = f"被拦截（{res.error}）"
            else:
                detail = f"失败（{res.error}）"
            print(f"  [{i + 1}/{len(all_asins)}] {asin} -> {detail}"
                  f"（第 {res.attempts} 次请求）", flush=True)

            # 熔断：连续多个页面被拦截，判定整体反爬，立即中止（不写失败值）
            if consecutive_blocked >= BLOCK_ABORT_THRESHOLD:
                blocked_systemic = True
                flush(batch, only_success=True)
                batch = {}
                print(f"\n[熔断] 连续 {consecutive_blocked} 个页面被反爬拦截，"
                      f"判定当前出口 IP 被亚马逊封锁，立即中止任务。", flush=True)
                print(f"        已处理 {i + 1}/{len(all_asins)} 个，"
                      f"其余 ASIN 不写入（保持空列，避免写入“{FAIL_TEXT}”污染数据）。",
                      flush=True)
                print("        处理建议：更换出口 IP/代理后重跑；"
                      "今日列已存在，重跑为覆盖写入，可自动补齐。", flush=True)
                break

            if (i + 1) % BATCH_SIZE == 0 or i == len(all_asins) - 1:
                action = "将写回" if dry_run else "已写回"
                flush(batch)
                print(f"  [批次写回] 进度 {i + 1}/{len(all_asins)}，"
                      f"本批 {len(batch)} 个{action}", flush=True)
                batch = {}
            if i < len(all_asins) - 1:
                time.sleep(random.uniform(REQUEST_INTERVAL_MIN, REQUEST_INTERVAL_MAX))
    finally:
        # 无论正常结束、熔断中止还是异常退出，都确保最后一个不足 20 的批次写回
        flush(batch)
        backend.close()

    # 3. 熔断中止：输出诊断摘要并按退出码 3 结束（跳过标黄对比）
    if blocked_systemic:
        ok = sum(1 for r in results.values() if r.status == "ok")
        nr = sum(1 for r in results.values() if r.status == "no_rating")
        blk = sum(1 for r in results.values() if r.status == "blocked")
        elapsed = int(time.time() - started)
        print("============ 运行中止（疑似反爬拦截） ============", flush=True)
        print(f"日期: {TODAY}", flush=True)
        print(f"已抓取: {len(results)} | 成功: {ok} | 无评分: {nr} | 被拦截: {blk}",
              flush=True)
        print(f"耗时: {elapsed}s", flush=True)
        print("说明: 被拦截/未处理的 ASIN 未写入，保持空列。换 IP 后重跑即可覆盖补齐。",
              flush=True)
        if not dry_run:
            elements = [
                {
                    "tag": "div",
                    "text": {
                        "content": (
                            f"⚠️ **亚马逊监控任务触发反爬熔断中止！**\n"
                            f"📅 **日期**：{TODAY}\n"
                            f"⏱️ **耗时**：{elapsed}s\n"
                            f"📊 **处理进度**：已尝试 {len(results)}/{len(all_asins)} 个 ASIN\n"
                            f"✅ **成功**：{ok} | ⚪ **无评分**：{nr} | 🚫 **被拦截**：{blk}\n\n"
                            f"💡 **说明**：连续 {BLOCK_ABORT_THRESHOLD} 个页面被风控拦截，已自动保存成功数据并安全熔断。请稍后更换出口 IP 或会话后重试。"
                        ),
                        "tag": "lark_md"
                    }
                }
            ]
            send_feishu_notification(
                title="🚨 亚马逊监控任务熔断告警",
                elements=elements,
                template="red"
            )
        return 3

    # 4. 对比前一天，不一致把当天单元格标黄
    highlight_summary = []
    total_highlighted = 0
    for wb in workbooks:
        wb_changes = []
        for info in wb.infos:
            cnt, desc = compare_and_highlight(info.name, dry_run, url=info.url)
            print(f"工作簿「{wb.title}」- 工作表「{info.name}」: {desc}", flush=True)
            if cnt > 0:
                wb_changes.append(f"  • {info.name}：{cnt} 处")
                total_highlighted += cnt
        if wb_changes:
            highlight_summary.append(f"• **[{wb.title}]({wb.url})**\n" + "\n".join(wb_changes))

    # 5. 摘要
    ok = sum(1 for r in results.values() if r.status == "ok")
    nr = sum(1 for r in results.values() if r.status == "no_rating")
    failed = {a: r.error for a, r in results.items() if r.status == "failed"}
    elapsed = int(time.time() - started)
    print("================ 运行摘要 ================", flush=True)
    print(f"日期: {TODAY}", flush=True)
    print(f"抓取: {len(results)} | 成功: {ok} | 无评分: {nr} | 失败: {len(failed)}",
          flush=True)
    if failed:
        print("失败明细:", flush=True)
        for asin, err in failed.items():
            print(f"  - {asin}: {err}", flush=True)
    print(f"耗时: {elapsed}s", flush=True)

    if not dry_run:
        status_icon = "✅" if not failed else "⚠️"
        tmpl = "blue" if not failed else "orange"
        highlight_text = "\n".join(highlight_summary) if highlight_summary else "各工作表数据与前一日对比无变动"
        fail_text = f"\n❌ **失败商品数**：{len(failed)}" if failed else ""
        links_text = "\n".join([f"🔗 [{wb.title}]({wb.url})" for wb in workbooks])
        card_content = (
            f"{status_icon} **今日亚马逊商品评分监控已完成！**\n"
            f"📅 **监控日期**：{TODAY}\n"
            f"⏱️ **任务耗时**：{elapsed}s\n"
            f"📊 **抓取统计**：总数 {len(results)} | 成功 {ok} | 无评分 {nr}{fail_text}\n"
            f"⭐ **评分/评论变动标黄**：共 {total_highlighted} 处\n{highlight_text}\n\n"
            f"📋 **监控表格**：\n{links_text}"
        )
        elements = [
            {
                "tag": "div",
                "text": {"content": card_content, "tag": "lark_md"}
            }
        ]
        send_feishu_notification(
            title=f"📊 亚马逊商品监控日报 ({TODAY})",
            elements=elements,
            template=tmpl
        )

    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except FatalError as e:
        print(f"致命错误: {e}", file=sys.stderr)
        try:
            send_feishu_notification(
                title="🚨 亚马逊监控任务致命异常",
                elements=[{
                    "tag": "div",
                    "text": {
                        "content": f"❌ **监控脚本发生致命错误，任务异常中断**\n\n**错误详情**：\n`{str(e)}`",
                        "tag": "lark_md"
                    }
                }],
                template="red"
            )
        except Exception:
            pass
        sys.exit(2)
