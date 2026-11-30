"""Explicit fixed-service protocol probe; does not establish runtime network safety.

An optional proxy applies only to the user-configured model and fixed Tavily API.
No arbitrary website is fetched, no library changes are made, no response bodies logged.
"""

import argparse
import asyncio
import json
from dataclasses import replace
from urllib.parse import urlsplit

import httpx

from topicwatch.config import Settings
from topicwatch.providers.live import LiveProvider
from topicwatch.schemas import TopicInput


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--proxy", help="Explicit local HTTP proxy for this diagnostic only")
    args = parser.parse_args()
    if args.proxy:
        parsed = urlsplit(args.proxy)
        if (parsed.scheme != "http" or parsed.hostname != "127.0.0.1" or not parsed.port
                or parsed.username or parsed.password or parsed.path or parsed.query or parsed.fragment):
            parser.error("Probe accepts only an explicit http://127.0.0.1:PORT proxy")
    settings = replace(Settings.from_env(), mode="live")
    settings.validate_live()
    transport = httpx.AsyncHTTPTransport(proxy=args.proxy, retries=0) if args.proxy else None
    provider = LiveProvider(settings, transport=transport)
    provider.timeout = 35
    topic = TopicInput(title="连接测试", description="这是一次模型接口连接测试。没有研究资料需要搜集，请直接调用 finish_run 结束。")
    context = {"topic": topic.model_dump(), "candidates": [], "library": [], "budget": {}, "mode": "live"}

    async def probe(kind, operation):
        try:
            result = await operation
            if kind == "model":
                return {"service": kind, "success": True, "action": result["tool"]}
            return {"service": kind, "success": True, "hits": [{"title": hit["title"], "url": hit["url"]} for hit in result]}
        except Exception as exc:
            # Whitelist exception type only; raw provider/auth response bodies never printed.
            return {"service": kind, "success": False, "error_type": type(exc).__name__}

    try:
        results = await asyncio.gather(
            probe("model", provider.action(context)),
            probe("search", provider.search("SWE-bench official benchmark evaluation", 3, [])),
        )
    finally:
        await provider.aclose()
    print(json.dumps({"scope": "fixed-service-protocol-only", "proxy_used": bool(args.proxy), "results": results},
                     ensure_ascii=False, indent=2))
    return 0 if all(result["success"] for result in results) else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
