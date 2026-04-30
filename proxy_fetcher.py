"""免费代理获取器 — 从多个公开源获取 HTTP 代理，并发验证后返回可用列表。

设计要点：
- 多源并发获取，正则提取 IP:PORT（不依赖源格式）
- 共享 aiohttp session 并发验证（批量 50 个，超时 3s），大幅提速
- 验证通过数量达标后提前终止，不浪费时间
- 支持按响应速度排序，优先返回快代理
- 可指定测试 URL，针对性验证代理对目标网站的可用性
"""

import asyncio
import logging
import re
import time

import aiohttp

logger = logging.getLogger(__name__)

# 代理验证测试 URL — 返回本机 IP 即可
_DEFAULT_TEST_URL = "http://httpbin.org/ip"

# 公开代理源列表 — 优先选择返回纯文本 IP:PORT 的源（解析快、稳定）
_PROXY_SOURCES = [
    # GitHub raw — 稳定，纯文本
    "https://raw.githubusercontent.com/TheSpeedX/PROXY-List/master/http.txt",
    "https://raw.githubusercontent.com/monosans/proxy-list/main/proxies/http.txt",
    "https://raw.githubusercontent.com/sunny9577/proxy-scraper/master/proxies.txt",
    "https://raw.githubusercontent.com/roosterkid/openproxylist/main/HTTPS_RAW.txt",
    # ProxyScrape API — 纯文本
    "https://api.proxyscrape.com/v2/?request=displayproxies&protocol=http&timeout=5000&country=all&ssl=all&anonymity=all",
    # 其他文本源
    "https://www.proxy-list.download/api/v1/get?type=http",
    "https://www.proxy-list.download/api/v1/get?type=https",
    "https://api.openproxylist.xyz/http.txt",
]

# IP:PORT 匹配正则 — 从任意文本格式中提取代理地址
_IP_PORT_RE = re.compile(r"\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3}:\d{2,5}")

# 每批验证的代理数量
_BATCH_SIZE = 50


class ProxyFetcher:
    """从多个免费代理源并发获取并快速验证代理。

    用法:
        fetcher = ProxyFetcher()
        proxies = await fetcher.fetch(max_proxies=10, validate_timeout=3)
        # proxies → [{"url": "http://1.2.3.4:8080", "latency_ms": 234}, ...]
    """

    def __init__(self, fetch_timeout: int = 10):
        """初始化获取器。

        Args:
            fetch_timeout: 从单个源获取代理的超时时间（秒）
        """
        self._fetch_timeout = aiohttp.ClientTimeout(total=fetch_timeout)

    async def fetch(
        self,
        max_proxies: int = 10,
        validate_timeout: int = 3,
        test_url: str | None = None,
    ) -> list[dict]:
        """从所有源并发获取代理，分批并发验证，返回可用列表。

        Args:
            max_proxies: 最多返回多少个经过验证的代理
            validate_timeout: 单个代理的验证超时（秒），建议 3-5s
            test_url: 验证时请求的目标 URL。默认用 httpbin，建议用实际目标网站
                      来筛选对该网站真正可用的代理

        Returns:
            代理信息列表，每个元素含 url 和 latency_ms，按速度升序排列
        """
        test_url = test_url or _DEFAULT_TEST_URL
        logger.info("正在从 %d 个源获取免费代理...", len(_PROXY_SOURCES))

        # ====== Phase 1: 并发获取 + 去重 ======
        all_proxies: set[str] = set()
        async with aiohttp.ClientSession(timeout=self._fetch_timeout) as session:
            tasks = [self._fetch_source(session, url) for url in _PROXY_SOURCES]
            results = await asyncio.gather(*tasks, return_exceptions=True)

            for i, result in enumerate(results):
                if isinstance(result, Exception):
                    logger.debug("源获取失败 %s: %s", _PROXY_SOURCES[i][:60], result)
                elif isinstance(result, list):
                    all_proxies.update(result)

        logger.info("获取 %d 个候选代理（去重后），开始批量验证...", len(all_proxies))
        if not all_proxies:
            logger.warning("未能从任何源获取到代理。提示：检查网络连接或代理源是否可访问")
            return []

        # ====== Phase 2: 分批并发验证（共享 session 提速） ======
        validated = await self._validate_batched(
            list(all_proxies), test_url, validate_timeout, max_proxies
        )

        logger.info(
            "验证完成: %d 个可用 / %d 个候选",
            len(validated),
            len(all_proxies),
        )
        return validated

    async def _fetch_source(
        self, session: aiohttp.ClientSession, url: str
    ) -> list[str]:
        """从单个源获取代理列表，正则提取 IP:PORT。"""
        try:
            async with session.get(url) as resp:
                if resp.status >= 400:
                    return []
                text = await resp.text()
                raw = _IP_PORT_RE.findall(text)
                # 统一添加 http:// 前缀
                return [
                    f"http://{addr}" if not addr.startswith("http") else addr
                    for addr in raw
                ]
        except asyncio.TimeoutError:
            return []
        except Exception:
            return []

    async def _validate_batched(
        self,
        candidates: list[str],
        test_url: str,
        timeout: int,
        max_count: int,
    ) -> list[dict]:
        """分批并发验证代理，达标后提前终止。

        性能优化：
        - 共享一个 ClientSession（避免每次创建新连接）
        - 随机采样最多 500 个候选（避免验证上千个无用代理）
        - 分批处理（每批 50 个），达标即停
        - 记录每个代理的响应延迟
        """
        # 随机采样，减少无效验证
        import random as _random
        sample_size = min(500, len(candidates))
        if len(candidates) > sample_size:
            candidates = _random.sample(candidates, sample_size)

        valid_timeout = aiohttp.ClientTimeout(total=timeout)
        connector = aiohttp.TCPConnector(limit=100, force_close=True)
        valid_proxies: list[dict] = []

        async with aiohttp.ClientSession(
            connector=connector, timeout=valid_timeout
        ) as session:
            for batch_start in range(0, len(candidates), _BATCH_SIZE):
                if len(valid_proxies) >= max_count:
                    break

                batch = candidates[batch_start: batch_start + _BATCH_SIZE]
                batch_num = batch_start // _BATCH_SIZE + 1
                total_batches = min(10, (len(candidates) + _BATCH_SIZE - 1) // _BATCH_SIZE)

                logger.debug("验证批次 %d/%d (%d 个)...",
                             batch_num, total_batches, len(batch))

                tasks = [self._test_one(session, p, test_url) for p in batch]
                results = await asyncio.gather(*tasks, return_exceptions=True)

                for result in results:
                    if isinstance(result, dict):
                        valid_proxies.append(result)
                        if len(valid_proxies) >= max_count:
                            break

        valid_proxies.sort(key=lambda p: p["latency_ms"])
        return valid_proxies[:max_count]

    async def _test_one(
        self, session: aiohttp.ClientSession, proxy: str, test_url: str
    ) -> dict | None:
        """测试单个代理是否可用，返回含延迟的代理信息。

        使用共享 session 复用连接池，避免为每个代理创建新 session。
        """
        try:
            start = time.monotonic()
            async with session.get(test_url, proxy=proxy) as resp:
                if 200 <= resp.status < 400:
                    latency_ms = int((time.monotonic() - start) * 1000)
                    return {"url": proxy, "latency_ms": latency_ms}
        except Exception:
            pass
        return None

    @staticmethod
    def to_url_list(proxies: list[dict]) -> list[str]:
        """从代理信息列表中提取纯 URL 列表，兼容旧接口。"""
        return [p["url"] for p in proxies]

    @staticmethod
    def to_proxy_strings(proxies: list[dict]) -> list[str]:
        """转为 'http://ip:port' 字符串列表。"""
        return [p["url"] for p in proxies]
