"""异步爬虫引擎 — 封装 aiohttp，集成代理池、Cookie 注入、反爬机制。

从 CrawlerMaterial 的 crawler.py 简化而来，核心改动：
- 构造函数直接接受 ProxyPool | None + SessionStore | None（去掉 setter 模式）
- _do_fetch() 中注入 SessionStore 的 Cookies 和 Headers
- 代理失败时自动标记并从池中移除，池耗尽时自动重置
- 请求链路：Semaphore 并发控制 → 随机延迟 → UA 轮换 → 代理选择 → 超时 → 重试

每条请求的完整执行顺序：
1. asyncio.Semaphore 控制并发数
2. DelayManager.sleep() 随机延迟
3. RetryManager 外层重试（每次重试重新选择 UA 和代理）
4. _do_fetch() 构建请求头（UA + Cookie + 自定义 Headers + Accept 等）
5. aiohttp 发起请求（含代理）
6. 计算 SHA-256 哈希用于内容变化检测
"""

import asyncio
import hashlib
import logging
import time

import aiohttp

from anti_crawl import DelayManager, ProxyPool, RetryManager, UserAgentPool
from session_store import SessionStore

logger = logging.getLogger(__name__)


class CrawlResult:
    """单次 HTTP 请求的结果。

    Attributes:
        url: 请求的 URL
        status_code: HTTP 状态码（0 表示连接失败）
        raw_html: 响应正文
        error_message: 错误信息（仅失败时有值）
        duration_ms: 请求耗时（毫秒）
        content_hash: 响应正文的 SHA-256 哈希（用于内容变化检测）
    """

    def __init__(
        self,
        url: str,
        status_code: int = 0,
        raw_html: str | None = None,
        error_message: str | None = None,
        duration_ms: int = 0,
        content_hash: str | None = None,
    ):
        self.url = url
        self.status_code = status_code
        self.raw_html = raw_html
        self.error_message = error_message
        self.duration_ms = duration_ms
        self.content_hash = content_hash

    @property
    def success(self) -> bool:
        """请求是否成功：状态码在 200-399 且无错误信息"""
        return (
            self.status_code is not None
            and 200 <= self.status_code < 400
            and self.error_message is None
        )

    def __repr__(self) -> str:
        status = "OK" if self.success else f"FAIL({self.status_code})"
        return (
            f"CrawlResult(url={self.url[:50]}..., "
            f"status={status}, "
            f"duration={self.duration_ms}ms)"
        )


class CrawlerEngine:
    """异步爬虫引擎 — 负责发起 HTTP 请求，集成反爬机制。

    用法:
        engine = CrawlerEngine(
            proxy_pool=proxy_pool,      # 可选
            session_store=session_store, # 可选
            concurrency=3,
            delay_min=1.0,
            delay_max=3.0,
            max_retries=3,
            timeout=30,
        )
        result = await engine.fetch("https://example.com")
        await engine.close()
    """

    def __init__(
        self,
        proxy_pool: ProxyPool | None = None,
        session_store: SessionStore | None = None,
        concurrency: int = 5,
        delay_min: float = 1.0,
        delay_max: float = 3.0,
        max_retries: int = 3,
        timeout: int = 30,
        max_redirects: int = 30,
        allow_redirects: bool = True,
    ):
        # 并发控制：asyncio.Semaphore 限制同时进行的请求数
        self._semaphore = asyncio.Semaphore(concurrency)

        # 反爬组件
        self._ua_pool = UserAgentPool()
        self._delay_mgr = DelayManager(delay_min, delay_max)
        self._retry_mgr = RetryManager(max_retries)

        # 代理与会话
        self._proxy_pool = proxy_pool
        self._session_store = session_store

        # 超时与重定向配置
        self._timeout = aiohttp.ClientTimeout(total=timeout)
        self._max_redirects = max_redirects
        self._allow_redirects = allow_redirects

        # aiohttp 会话（懒创建）
        self._session: aiohttp.ClientSession | None = None

    async def _get_session(self) -> aiohttp.ClientSession:
        """获取或创建 aiohttp ClientSession（懒初始化 + 复用）。

        使用 TCPConnector(limit=0) 无连接数上限（由 Semaphore 控制并发），
        force_close=False 启用 HTTP keep-alive。
        """
        if self._session is None or self._session.closed:
            connector = aiohttp.TCPConnector(limit=0, force_close=False)
            self._session = aiohttp.ClientSession(
                connector=connector,
                timeout=self._timeout,
            )
        return self._session

    def _build_request_kwargs(self) -> dict:
        """构建请求参数（headers, cookies, proxy）。

        每次调用都重新随机选择 UA 和代理，保证重试时自动轮换。
        """
        headers = {
            "User-Agent": self._ua_pool.random(),
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
            "Accept-Encoding": "gzip, deflate",
        }

        if self._session_store:
            custom_headers = self._session_store.get_headers()
            if custom_headers:
                headers.update(custom_headers)

        kwargs = {
            "headers": headers,
            "max_redirects": self._max_redirects,
            "allow_redirects": self._allow_redirects,
        }

        # 随机选择代理
        if self._proxy_pool:
            proxy = self._proxy_pool.random()
            if proxy:
                kwargs["proxy"] = proxy

        # 注入 Cookie
        if self._session_store:
            cookies = self._session_store.get_cookies()
            if cookies:
                kwargs["cookies"] = cookies

        return kwargs

    async def _do_fetch(self, url: str) -> CrawlResult:
        """执行单次 HTTP GET 请求。

        连接层错误（代理失效、超时、DNS 等）→ 抛出异常让 RetryManager 重试。
        重定向循环 → 返回 CrawlResult（不重试）。
        HTTP 响应（无论状态码）→ 正常返回 CrawlResult。
        """
        kwargs = self._build_request_kwargs()
        proxy = kwargs.get("proxy")
        session = await self._get_session()
        start = time.monotonic()

        try:
            async with session.get(url, **kwargs) as resp:
                body = await resp.text()
                duration_ms = int((time.monotonic() - start) * 1000)
                content_hash = hashlib.sha256(body.encode()).hexdigest()

                logger.info("HTTP %d %s → %d bytes, %dms",
                            resp.status, url[:80], len(body), duration_ms)

                return CrawlResult(
                    url=url, status_code=resp.status, raw_html=body,
                    duration_ms=duration_ms, content_hash=content_hash,
                )

        except Exception as e:
            duration_ms = int((time.monotonic() - start) * 1000)

            # 重定向循环 → 不重试，直接返回错误结果
            from aiohttp.client_exceptions import TooManyRedirects
            if isinstance(e, TooManyRedirects):
                logger.warning("重定向循环 (%d 次): %s。建议设置 crawler.follow_redirects=false",
                               self._max_redirects, url)
                return CrawlResult(url=url, status_code=0,
                                   error_message=f"重定向循环({self._max_redirects}次): {e}",
                                   duration_ms=duration_ms)

            # 代理失败 → 标记并从池中移除
            if proxy and self._proxy_pool:
                self._proxy_pool.mark_failed(proxy)
                logger.warning("代理 %s 已标记失效: %s", proxy, e)

            # 连接层错误 → 抛出以触发重试（下一次会选不同的代理）
            logger.warning("请求失败 %s: %s (%dms)", url[:80], e, duration_ms)
            raise

    async def fetch(self, url: str) -> CrawlResult:
        """发起 HTTP GET 请求（含并发控制、延迟、重试和代理降级）。

        完整链路：
        1. Semaphore 并发控制
        2. 随机延迟（反爬）
        3. 带代理重试 max_retries 次（每次换 UA + 代理，含指数退避）
        4. 代理全部失败 → 自动降级为直连再试一次
        5. 直连也失败 → 返回失败结果
        """
        async with self._semaphore:
            await self._delay_mgr.sleep()

            try:
                return await self._retry_mgr.execute(self._do_fetch, url)
            except Exception as e:
                # 如果使用了代理且全部失败 → 降级为直连
                if self._proxy_pool:
                    logger.warning(
                        "所有代理均失败 (%d 次重试已耗尽)，降级为直连请求...",
                        self._retry_mgr.max_retries,
                    )
                    saved_pool = self._proxy_pool
                    self._proxy_pool = None
                    try:
                        return await self._do_fetch(url)
                    except Exception as e2:
                        return CrawlResult(
                            url=url, status_code=0,
                            error_message=f"代理和直连均失败: {e2}",
                        )
                    finally:
                        self._proxy_pool = saved_pool

                return CrawlResult(
                    url=url, status_code=0,
                    error_message=f"请求失败(重试{self._retry_mgr.max_retries}次): {e}",
                )

    async def close(self):
        """关闭 aiohttp 会话，释放连接资源"""
        if self._session and not self._session.closed:
            await self._session.close()
            logger.debug("CrawlerEngine session 已关闭")
