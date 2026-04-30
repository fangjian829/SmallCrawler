#!/usr/bin/env python3
"""SmallCrawler — 动态代理爬虫工具（FastAPI Web 服务 + CLI 双模式）。

Web API 模式:
    uvicorn main:app --host 0.0.0.0 --port 8000 --reload
    POST /api/crawl  — 提交爬取任务（JSON body），同步返回结果
    GET  /health      — 健康检查

CLI 模式:
    python main.py config.yaml           # YAML 配置文件
    python main.py config.yaml -o table  # 表格输出

模块职责:
    config.py         — Pydantic 模型 + YAML 加载
    session_store.py  — Cookie / 自动登录
    proxy_fetcher.py  — 免费代理获取 + 验证
    engine.py         — aiohttp 异步爬虫
    extractor.py      — CSS/XPath 提取
    mapper.py         — group_key 行对齐 + 数据转换
    anti_crawl.py     — UA 池、延迟、重试、代理池
"""

import argparse
import asyncio
import csv
import io
import json
import logging
import sys
from datetime import datetime, timezone

from fastapi import FastAPI
from fastapi.responses import JSONResponse

from config import CrawlConfig, load_config
from engine import CrawlerEngine
from extractor import HtmlExtractor
from mapper import RowAligner
from proxy_fetcher import ProxyFetcher
from anti_crawl import ProxyPool
from session_store import SessionStore

logger = logging.getLogger("smallcrawler")

# ========== FastAPI 应用 ==========

app = FastAPI(
    title="SmallCrawler API",
    description="动态代理爬虫微服务 — 提交 URL + 规则，返回结构化数据",
    version="1.0.0",
)


# ========== 核心编排（CLI 和 API 共用） ==========

async def execute_crawl(config: CrawlConfig) -> tuple[list[dict], dict]:
    """执行完整的爬取 → 提取 → 映射流程。

    Args:
        config: 已验证的 CrawlConfig 实例

    Returns:
        (rows, stats) 元组:
        - rows: 提取并转换后的数据行列表
        - stats: 统计信息字典，包含 url, status_code, duration_ms,
                 items_fetched, rules_count, content_hash, error
    """
    stats = {
        "url": config.url,
        "status_code": 0,
        "duration_ms": 0,
        "items_fetched": 0,
        "rules_count": len(config.rules),
        "content_hash": None,
        "error": None,
    }

    extractor = HtmlExtractor()
    aligner = RowAligner()
    start_time = datetime.now(timezone.utc)

    # ====== Step 1: 处理登录态 ======
    session_store = None
    if config.session:
        session_store = SessionStore(config.session)
        if config.session.has_auto_login():
            try:
                await session_store.ensure_authenticated()
            except Exception as e:
                stats["error"] = f"自动登录失败: {e}"
                return [], stats
        if session_store.has_credentials():
            logger.info(
                "已加载 %d 个 Cookie, %d 个自定义 Header",
                len(session_store.get_cookies()),
                len(session_store.get_headers()),
            )

    # ====== Step 2: 获取代理 ======
    proxy_pool = None
    if config.proxy.enabled:
        fetcher = ProxyFetcher()
        proxy_list = await fetcher.fetch(
            max_proxies=config.proxy.max_proxies,
            validate_timeout=config.proxy.validate_timeout,
            test_url=config.url,  # 用目标 URL 验证代理
        )
        if proxy_list:
            # proxy_list 是 list[dict]，转为 URL 字符串给 ProxyPool
            proxy_urls = [p["url"] for p in proxy_list]
            proxy_pool = ProxyPool(proxy_urls)
            latencies = [f'{p["latency_ms"]}ms' for p in proxy_list[:5]]
            logger.info("代理池就绪: %d 个代理可用 (前5个延迟: %s)", len(proxy_pool), ", ".join(latencies))
        else:
            logger.warning("未能获取到可用代理，将直连请求")

    # ====== Step 3: 发起 HTTP 请求 ======
    engine = CrawlerEngine(
        proxy_pool=proxy_pool,
        session_store=session_store,
        concurrency=config.crawler.concurrency,
        delay_min=config.crawler.delay_min,
        delay_max=config.crawler.delay_max,
        max_retries=config.crawler.max_retries,
        timeout=config.crawler.timeout,
        allow_redirects=config.crawler.follow_redirects,
    )

    try:
        result = await engine.fetch(config.url)
        stats["status_code"] = result.status_code
        stats["duration_ms"] = result.duration_ms
        stats["content_hash"] = result.content_hash

        if not result.success:
            stats["error"] = result.error_message or f"HTTP {result.status_code}"
            return [], stats

        if not result.raw_html:
            stats["error"] = "响应正文为空"
            return [], stats

    finally:
        await engine.close()

    # ====== Step 4: HTML 抽取 ======
    extracted = extractor.extract(result.raw_html, config.rules)
    for field in extracted:
        logger.debug(
            "规则 '%s': %d 个值, group_key=%s",
            field.rule_name,
            len(field.values),
            field.group_key,
        )

    # ====== Step 5: 行对齐 + 数据转换 ======
    rows = aligner.align(extracted, config.rules)
    stats["items_fetched"] = len(rows)

    elapsed = (datetime.now(timezone.utc) - start_time).total_seconds()
    logger.info(
        "完成: %d 行记录, %d 条规则, HTTP %d, 耗时 %.1fs",
        len(rows),
        len(config.rules),
        result.status_code,
        elapsed,
    )

    return rows, stats


# ========== API 端点 ==========

@app.post("/api/crawl")
async def api_crawl(body: CrawlConfig):
    """提交爬取任务，同步等待完成并返回结果。

    请求体为 CrawlConfig 的 JSON 格式，字段说明见 config.py。

    示例请求:
    ```json
    {
      "url": "https://httpbin.org/",
      "rules": [
        {"name": "title", "selector": "title", "attribute": "text"}
      ]
    }
    ```

    响应格式:
    ```json
    {
      "success": true,
      "data": [{"title": "httpbin.org"}],
      "stats": {"url": "...", "status_code": 200, "duration_ms": 1234,
                "items_fetched": 1, "rules_count": 1, "content_hash": "...",
                "error": null}
    }
    ```

    注：请求成功和爬取失败都返回 HTTP 200，通过 success 字段区分。
    Pydantic 验证失败时返回 HTTP 422。
    """
    rows, stats = await execute_crawl(body)
    return JSONResponse(content={
        "success": stats["error"] is None,
        "data": rows,
        "stats": stats,
        "error": stats["error"],
    })


@app.get("/health")
async def health():
    """健康检查端点"""
    return {"status": "ok"}


# ========== 输出格式化（CLI 模式使用） ==========

def format_json(rows: list[dict]) -> str:
    """格式化为 JSON 字符串（缩进 2，确保中文可读）"""
    return json.dumps(rows, indent=2, ensure_ascii=False, default=str)


def format_csv(rows: list[dict]) -> str:
    """格式化为 CSV 字符串"""
    if not rows:
        return ""
    output = io.StringIO()
    writer = csv.DictWriter(output, fieldnames=rows[0].keys())
    writer.writeheader()
    writer.writerows(rows)
    return output.getvalue()


def format_table(rows: list[dict]) -> str:
    """格式化为终端表格（优先使用 rich 库）"""
    if not rows:
        return "(无数据)"

    try:
        from rich.console import Console
        from rich.table import Table

        console = Console()
        table = Table(title="爬取结果", show_header=True, header_style="bold cyan")
        for key in rows[0].keys():
            table.add_column(key)
        for row in rows:
            table.add_row(*[str(v) for v in row.values()])
        with console.capture() as capture:
            console.print(table)
        return capture.get()
    except ImportError:
        # 回退：简单的等宽文本格式
        keys = list(rows[0].keys())
        col_widths = {
            k: max(len(k), max(len(str(r.get(k, ""))) for r in rows))
            for k in keys
        }

        def fmt_row(vals):
            return " | ".join(
                str(v).ljust(col_widths[k]) for k, v in zip(keys, vals)
            )

        header = fmt_row(keys)
        sep = "-+-".join("-" * col_widths[k] for k in keys)
        body = "\n".join(fmt_row([r.get(k, "") for k in keys]) for r in rows)
        return f"{header}\n{sep}\n{body}"


FORMATTERS = {
    "json": format_json,
    "csv": format_csv,
    "table": format_table,
}


# ========== CLI 模式 ==========

def build_parser() -> argparse.ArgumentParser:
    """构建 CLI 参数解析器"""
    parser = argparse.ArgumentParser(
        prog="smallcrawler",
        description="动态代理爬虫工具 — 从网页提取结构化数据",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "示例:\n"
            "  python main.py config.yaml                # 使用配置文件运行\n"
            "  python main.py config.yaml -o table        # 表格输出\n"
            "  python main.py config.yaml -f result.json  # 写入文件\n"
            "  python main.py config.yaml --no-proxy -v   # 禁用代理 + 详细日志\n"
            "\n启动 Web API:\n"
            "  uvicorn main:app --host 0.0.0.0 --port 8000 --reload\n"
        ),
    )
    parser.add_argument("config", help="YAML 配置文件路径")
    parser.add_argument(
        "-o", "--output", choices=["json", "csv", "table"], default=None,
        help="输出格式（覆盖配置文件中的 output.format）",
    )
    parser.add_argument(
        "-f", "--output-file", default=None,
        help="输出文件路径（覆盖配置文件中的 output.file），默认输出到 stdout",
    )
    parser.add_argument(
        "--no-proxy", action="store_true",
        help="禁用代理（覆盖配置文件中的 proxy.enabled）",
    )
    parser.add_argument(
        "--no-proxy-refresh", action="store_true",
        help="跳过启动时的代理刷新",
    )
    parser.add_argument(
        "-v", "--verbose", action="store_true",
        help="启用 DEBUG 级别日志",
    )
    return parser


def main():
    """CLI 入口"""
    parser = build_parser()
    args = parser.parse_args()

    # 配置日志
    log_level = logging.DEBUG if args.verbose else logging.INFO
    logging.basicConfig(
        level=log_level,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )

    # 加载 YAML 配置
    try:
        config = load_config(args.config)
    except FileNotFoundError:
        logger.error("配置文件不存在: %s", args.config)
        sys.exit(1)
    except Exception as e:
        logger.error("配置加载失败: %s", e)
        sys.exit(1)

    # 处理 CLI 覆盖项
    if args.no_proxy:
        config.proxy.enabled = False

    if config.name:
        logger.info("任务: %s", config.name)

    # 执行爬取
    try:
        rows, stats = asyncio.run(execute_crawl(config))
    except KeyboardInterrupt:
        logger.info("用户中断")
        sys.exit(130)
    except Exception as e:
        logger.exception("未预期的错误: %s", e)
        sys.exit(1)

    if stats["error"]:
        logger.error("爬取失败: %s", stats["error"])
        sys.exit(1)

    if not rows:
        logger.warning("未提取到任何数据")
        sys.exit(0)

    # 格式化并输出
    output_format = args.output or config.output.format
    formatter = FORMATTERS.get(output_format, format_json)
    output_str = formatter(rows)

    output_file = args.output_file or config.output.file
    if output_file:
        with open(output_file, "w", encoding="utf-8") as f:
            f.write(output_str)
        logger.info("结果已写入: %s", output_file)
    else:
        print(output_str)


if __name__ == "__main__":
    main()
