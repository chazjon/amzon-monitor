# -*- coding: utf-8 -*-
"""
fetching/omkar_backend.py — 基于 omkarcloud/amazon-scraper 核心反爬穿透算法的原生抓取驱动

核心防封机制：
1. 真实浏览器 TLS/JA3 指纹模拟（curl_cffi impersonate="chrome"）
2. 完整会话预热（Session Warm-up）：先访问首页生成合法 session-id、ubid、i18n-prefs、lc-main 等 Cookie，并提取 glow_token
3. 伪装同站搜索链路 Referer（https://www.amazon.com/s?k=...），防止冷访问触发直接反爬
4. 自动 Akamai Proof-of-Work (PoW) 求解：
   遇到 bm-verify / _sec/verify 拦截页时，即时提取特征参数并在本地计算 PoW，POST 验证解锁真实页面
5. 点击式静默验证码穿透（Click-through Captcha）：
   遇到无需填写字符的“点击按钮继续”表单（/errors_page/validateCaptcha）自动提取 hidden 字段提交激活通行 Cookie
6. 自动递增会话管理与智能退休重置：当遭遇软拦截或 503 时废弃当前 Session，重新建立预热会话
"""

import html as html_lib
import random
import re
import time
from typing import Optional

from curl_cffi import requests as curl_requests

from .base import BaseBackend, PageResponse

TIMEOUT = 35

USER_AGENTS = [
    {
        "user-agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36",
        "sec-ch-ua": '"Chromium";v="128", "Not;A=Brand";v="24", "Google Chrome";v="128"',
        "sec-ch-ua-mobile": "?0",
        "sec-ch-ua-platform": '"macOS"',
    },
    {
        "user-agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36",
        "sec-ch-ua": '"Chromium";v="128", "Not;A=Brand";v="24", "Google Chrome";v="128"',
        "sec-ch-ua-mobile": "?0",
        "sec-ch-ua-platform": '"Windows"',
    },
    {
        "user-agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/127.0.0.0 Safari/537.36",
        "sec-ch-ua": '"Chromium";v="127", "Not;A=Brand";v="24", "Google Chrome";v="127"',
        "sec-ch-ua-mobile": "?0",
        "sec-ch-ua-platform": '"macOS"',
    },
]

PAGE_HEADERS = {
    "accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
    "accept-language": "en-US,en;q=0.9",
    "sec-fetch-dest": "document",
    "sec-fetch-mode": "navigate",
    "sec-fetch-site": "same-origin",
    "sec-fetch-user": "?1",
    "upgrade-insecure-requests": "1",
}

_POW_RE = re.compile(r'var i = (\d+); var j = i \+ Number\("(\d+)" \+ "(\d+)"\)')
_POW_TOKEN_RE = re.compile(r'"bm-verify": "([^"]+)"')
_GLOW_TOKEN_RE = re.compile(r'anti-csrftoken-a2z(?:&quot;|"):(?:&quot;|")([^&"]+)')
_CLICK_FORM_RE = re.compile(r'<form[^>]*action="(/errors[^"]*/validateCaptcha)"[^>]*>(.*?)</form>', re.S | re.I)
_HIDDEN_RE = re.compile(r'<input[^>]*type="hidden"[^>]*name="([^"]+)"[^>]*value="([^"]*)"', re.I)


def is_click_through(text: str) -> bool:
    """无图片字符的纯点击表单验证"""
    return (
        "validateCaptcha" in text
        and "captchacharacters" not in text
        and len(text) < 20000
        and _CLICK_FORM_RE.search(text) is not None
    )


def is_pow(text: str) -> bool:
    """Akamai interstitial Proof-of-Work 页面"""
    return "bm-verify" in text and "_sec/verify" in text and len(text) < 20000


def is_dogs(text: str) -> bool:
    return "Sorry! Something went wrong" in text and len(text) < 20000


def is_captcha(text: str) -> bool:
    return "Enter the characters you see below" in text or "Type the characters you see in this image" in text


class OmkarAmazonBackend(BaseBackend):
    """
    原生集成的 Amazon 防封驱动后端
    """

    def __init__(
        self,
        base_url: str = "https://www.amazon.com",
        fingerprint: str = "chrome",
        proxy: Optional[str] = None,
        timeout: int = TIMEOUT,
        max_session_uses: int = 50,
    ):
        self.base_url = base_url.rstrip("/")
        self.fingerprint = fingerprint
        self.proxy = proxy
        self.timeout = timeout
        self.max_session_uses = max_session_uses

        self.sess: Optional[curl_requests.Session] = None
        self.ua_headers = random.choice(USER_AGENTS)
        self.session_uses = 0
        self.warmed = False
        self.glow_token = None

    def _build_session(self) -> curl_requests.Session:
        self.ua_headers = random.choice(USER_AGENTS)
        sess = curl_requests.Session(
            impersonate=self.fingerprint,
            timeout=self.timeout,
        )
        if self.proxy:
            sess.proxies = {"http": self.proxy, "https": self.proxy}

        # 预设必要的基础 Cookie
        domain = ".amazon.com"
        sess.cookies.set("i18n-prefs", "USD", domain=domain)
        sess.cookies.set("lc-main", "en_US", domain=domain)
        return sess

    def _ensure_session(self) -> curl_requests.Session:
        if self.sess is None or self.session_uses >= self.max_session_uses:
            self.reset_session()
        return self.sess

    def reset_session(self) -> None:
        """重置或销毁当前 Session，建立全新的预热会话"""
        if self.sess:
            try:
                self.sess.close()
            except Exception:
                pass
        self.sess = self._build_session()
        self.session_uses = 0
        self.warmed = False
        self.glow_token = None

    def _headers(self, custom: Optional[dict] = None) -> dict:
        hdrs = dict(PAGE_HEADERS)
        hdrs.update(self.ua_headers)
        if custom:
            hdrs.update(custom)
        return hdrs

    def _warm(self) -> None:
        """会话预热：请求首页换取合法的会话 Cookie 及令牌"""
        if self.warmed or not self.sess:
            return

        try:
            resp = self.sess.get(f"{self.base_url}/", headers=self._headers())
            text = resp.text or ""

            if is_click_through(text):
                self._click_through(resp)
            elif is_pow(text):
                self._solve_pow(text)

            match = _GLOW_TOKEN_RE.search(text)
            if match:
                self.glow_token = match.group(1)

            self.warmed = True
        except Exception:
            # 预热如果偶发超时不直接崩溃，后续请求仍会带基础 Cookie 尝试
            self.warmed = True

    def _solve_pow(self, text: str) -> bool:
        """求解 Akamai Proof-of-Work"""
        if not self.sess:
            return False
        match = _POW_RE.search(text)
        token = _POW_TOKEN_RE.search(text)
        if not (match and token):
            return False

        pow_value = int(match.group(1)) + int(match.group(2) + match.group(3))
        try:
            resp = self.sess.post(
                f"{self.base_url}/_sec/verify?provider=interstitial",
                json={"bm-verify": token.group(1), "pow": pow_value},
                headers=self._headers({
                    "content-type": "application/json",
                    "origin": self.base_url,
                }),
            )
            return resp.status_code == 200
        except Exception:
            return False

    def _click_through(self, resp) -> bool:
        """提交静默表单通过验证"""
        if not self.sess:
            return False
        text = resp.text or ""
        match = _CLICK_FORM_RE.search(text)
        if not match:
            return False

        fields = {
            name: html_lib.unescape(val)
            for name, val in _HIDDEN_RE.findall(match.group(2))
        }
        try:
            target_url = f"{self.base_url}{match.group(1)}"
            ans = self.sess.get(
                target_url,
                params=fields,
                headers=self._headers({"referer": str(resp.url)}),
                allow_redirects=False,
            )
            return ans.status_code in (200, 301, 302, 303) and not is_captcha(ans.text or "")
        except Exception:
            return False

    def get(self, url: str) -> PageResponse:
        """抓取目标 URL，内置自动预热、防封穿透及重试机制"""
        sess = self._ensure_session()
        self._warm()

        # 伪装同站搜索 Referer
        referer = f"{self.base_url}/s?k=amazon"
        headers = self._headers({"referer": referer})

        try:
            resp = sess.get(url, headers=headers, allow_redirects=True)
            self.session_uses += 1
            text = resp.text or ""

            # 1. 检查是否触发 Akamai PoW
            if is_pow(text):
                if self._solve_pow(text):
                    resp = sess.get(url, headers=headers, allow_redirects=True)
                    text = resp.text or ""

            # 2. 检查是否触发静默点击验证码
            clicks = 0
            while clicks < 2 and is_click_through(text):
                clicks += 1
                if not self._click_through(resp):
                    break
                resp = sess.get(url, headers=headers, allow_redirects=True)
                text = resp.text or ""

            # 3. 如果遭遇了实质性验证码或 503 dogs 页面，说明本 session 已经被风控标记，重置 session
            if is_captcha(text) or is_dogs(text) or resp.status_code == 503:
                self.reset_session()

            return PageResponse(
                url=str(resp.url),
                status=resp.status_code,
                text=text,
                backend="omkar",
                fingerprint=self.fingerprint,
                proxy=self.proxy or "",
            )

        except Exception as e:
            # 发生网络异常时销毁 session
            self.reset_session()
            return PageResponse(
                url=url,
                status=0,
                text="",
                backend="omkar",
                fingerprint=self.fingerprint,
                proxy=self.proxy or "",
                error=f"{type(e).__name__}: {e}",
            )

    def close(self) -> None:
        if self.sess:
            try:
                self.sess.close()
            except Exception:
                pass
            self.sess = None
