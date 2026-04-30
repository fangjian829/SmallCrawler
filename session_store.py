"""会话管理 — 处理 Cookie 注入和自动登录，使爬虫能访问需要认证的页面。

三种登录态提供方式（优先级从高到低）：
1. cookie_string: 从浏览器 DevTools 复制粘贴完整的 Cookie 字符串
2. cookies: 以字典形式指定单个 Cookie 键值对
3. 自动登录: 通过 login_url + login_data 提交登录请求，自动提取返回的 Cookie。
   支持两种 token 提取方式：
   - Set-Cookie 响应头（自动提取）
   - JSON body 中的 token（需配置 login_token_path + login_cookie_name）

所有方式最终统一为 cookies 字典 + headers 字典，由 engine.py 注入到 HTTP 请求中。
"""

import logging
from urllib.parse import urljoin, urlparse

import aiohttp
from parsel import Selector

from config import SessionConfig

logger = logging.getLogger(__name__)


class SessionStore:
    """管理爬虫请求的登录态（Cookies + Headers）。

    用法:
        store = SessionStore(session_config)
        # 如果配置了自动登录，先执行登录
        await store.ensure_authenticated()
        # 获取 Cookies 和 Headers 用于 HTTP 请求
        cookies = store.get_cookies()
        headers = store.get_headers()
    """

    def __init__(self, config: SessionConfig):
        self._config = config
        self._cookies: dict[str, str] = {}
        self._headers: dict[str, str] = {}

        # 1. 解析 cookie_string → cookies 字典
        if config.cookie_string:
            for part in config.cookie_string.split(";"):
                part = part.strip()
                if "=" in part:
                    key, _, val = part.partition("=")
                    self._cookies[key.strip()] = val.strip()
            logger.info(
                "从 cookie_string 解析到 %d 个 Cookie: %s",
                len(self._cookies),
                list(self._cookies.keys()),
            )

        # 2. 合并显式声明的 cookies（覆盖 cookie_string 中同名的）
        if config.cookies:
            self._cookies.update(config.cookies)
            logger.info(
                "合并显式 cookies，当前共 %d 个: %s",
                len(self._cookies),
                list(self._cookies.keys()),
            )

        # 3. 自定义请求头
        if config.headers:
            self._headers.update(config.headers)
            logger.info("已加载 %d 个自定义请求头", len(self._headers))

        # 4. 自动登录配置（延迟到 ensure_authenticated 时执行）
        self._has_auto_login = config.has_auto_login()

    def get_cookies(self) -> dict[str, str]:
        """获取所有 Cookie"""
        return self._cookies.copy()

    def get_headers(self) -> dict[str, str]:
        """获取所有自定义请求头"""
        return self._headers.copy()

    def has_credentials(self) -> bool:
        """是否有任何形式的身份凭证（Cookies 或自动登录）"""
        return bool(self._cookies) or self._has_auto_login

    async def ensure_authenticated(self):
        """如果配置了自动登录，执行登录请求并将返回的 Cookie 合并到 _cookies。

        登录流程：
        1. 用配置的 login_method（POST/GET）+ login_data 发送登录请求
        2. 从响应的 Set-Cookie 头提取 Cookie
        3. 可选：用 login_selector 验证登录是否成功

        Raises:
            RuntimeError: 登录请求返回非 2xx 状态码
            ValueError: login_selector 验证失败（登录后页面未找到指定元素）
        """
        if not self._has_auto_login:
            return

        cfg = self._config
        logger.info("正在执行自动登录: %s %s", cfg.login_method, cfg.login_url)

        timeout = aiohttp.ClientTimeout(total=30)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            # 发送登录请求
            request_kwargs = {
                "headers": {
                    "User-Agent": (
                        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                        "AppleWebKit/537.36 (KHTML, like Gecko) "
                        "Chrome/125.0.0.0 Safari/537.36"
                    ),
                    "Content-Type": "application/x-www-form-urlencoded",
                },
            }
            if cfg.login_method == "POST":
                request_kwargs["data"] = cfg.login_data
            else:
                request_kwargs["params"] = cfg.login_data

            async with session.request(
                cfg.login_method, cfg.login_url, **request_kwargs
            ) as resp:
                if resp.status >= 400:
                    body = await resp.text()
                    raise RuntimeError(
                        f"登录失败: HTTP {resp.status}\n{body[:500]}"
                    )
                logger.info("登录请求返回 HTTP %d", resp.status)

                # 方式1: 提取响应 Set-Cookie
                resp_cookies = {k: v.value for k, v in resp.cookies.items()}
                if resp_cookies:
                    self._cookies.update(resp_cookies)
                    logger.info(
                        "从登录响应 Set-Cookie 提取到 %d 个: %s",
                        len(resp_cookies),
                        list(resp_cookies.keys()),
                    )

                # 方式2: 从 JSON body 中提取 token 并转为 Cookie
                if cfg.login_token_path and cfg.login_cookie_name:
                    body = await resp.text()
                    try:
                        import json
                        data = json.loads(body)
                        token = data
                        for key in cfg.login_token_path.split("."):
                            token = token.get(key) if isinstance(token, dict) else None
                            if token is None:
                                break
                        if token:
                            self._cookies[cfg.login_cookie_name] = str(token)
                            logger.info(
                                "从登录 JSON 提取 token: %s → cookie '%s'",
                                cfg.login_token_path,
                                cfg.login_cookie_name,
                            )
                        else:
                            logger.warning(
                                "登录 JSON 中未找到 token 路径 '%s'，响应: %s",
                                cfg.login_token_path,
                                body[:300],
                            )
                    except (json.JSONDecodeError, KeyError, TypeError) as e:
                        logger.warning("解析登录 JSON 失败: %s", e)

                # 如果配置了 login_selector，获取目标页面验证登录成功
                if cfg.login_selector:
                    body = await resp.text()
                    sel = Selector(text=body)
                    if not sel.css(cfg.login_selector):
                        raise ValueError(
                            f"登录验证失败: 未找到选择器 '{cfg.login_selector}'。"
                            f"请检查 login_url/login_data 是否正确。"
                        )
                    logger.info("登录验证成功: %s 已找到", cfg.login_selector)

        if not self._cookies:
            logger.warning(
                "自动登录完成但未获取到任何 Cookie。"
                "如果目标网站使用其他认证方式（如 Authorization header），"
                "请在 session.headers 中配置。"
            )
