"""Local CLI. Fixture demonstrations are explicitly synthetic and never use keys."""

import argparse
import asyncio
import json
import sys
from dataclasses import replace

from .config import Settings
from .runtime import Runtime
from .store import Store


def emit(value):
    print(json.dumps(value, ensure_ascii=False, indent=2))


async def execute(settings, store, topic_id, count=1):
    runtime = Runtime(store, settings)
    await runtime.start()
    results = []
    try:
        for _ in range(count):
            run = await runtime.enqueue(topic_id)
            result = await runtime.wait(run["id"])
            results.append(result)
            if result["status"] == "failed":
                break
    finally:
        await runtime.close()
    return results


def parser():
    root = argparse.ArgumentParser(prog="topicwatch", description="Local evidence-backed topic library")
    commands = root.add_subparsers(dest="command", required=True)
    commands.add_parser("doctor", help="Check live configuration without showing secrets or sending requests")
    serve = commands.add_parser("serve", help="Serve the local web application")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", default=8765, type=int)
    serve.add_argument("--mode", choices=["live", "fixture"])
    run = commands.add_parser("run", help="Run an existing topic")
    run.add_argument("--topic-id", required=True)
    run.add_argument("--mode", choices=["live", "fixture"])
    demo = commands.add_parser("demo", help="Two-run demonstration; fixture is synthetic")
    demo.add_argument("--mode", choices=["live", "fixture"])
    commands.add_parser("evaluate-traps", help="Forward to the isolated input-validation evaluator")
    topics = commands.add_parser("topics", help="Create or list topics")
    topic_commands = topics.add_subparsers(dest="topic_command", required=True)
    create = topic_commands.add_parser("create")
    create.add_argument("--title", required=True)
    create.add_argument("--description", required=True)
    create.add_argument("--language-preference", choices=["any", "zh", "en"], default="any")
    create.add_argument("--allowed-domain", action="append", default=[])
    create.add_argument("--max-new-items", type=int, default=5)
    topic_commands.add_parser("list")
    return root


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] == "evaluate-traps":
        from .evaluation import main as evaluate

        return evaluate(argv[1:])
    args = parser().parse_args(argv)
    try:
        settings = Settings.from_env()
        if args.command == "doctor":
            from .diagnostics import configuration_report

            report = configuration_report(settings)
            emit(report)
            return 0 if report["configuration_complete"] else 2
        if getattr(args, "mode", None):
            settings = replace(settings, mode=args.mode)
        store = Store(settings.data_dir)
        if args.command == "serve":
            import uvicorn

            from .app import create_app

            settings = replace(settings, host=args.host, port=args.port)
            uvicorn.run(create_app(settings=settings, store=store), host=args.host, port=args.port, workers=1)
            return 0
        if args.command == "topics":
            if args.topic_command == "list":
                emit(store.list_topics())
            else:
                emit(
                    store.create_topic(
                        {
                            "title": args.title,
                            "description": args.description,
                            "language_preference": args.language_preference,
                            "allowed_domains": args.allowed_domain,
                            "max_new_items": args.max_new_items,
                        }
                    )
                )
            return 0
        if args.command == "demo":
            t = store.create_topic(
                {
                    "title": "AI Agent 评测",
                    "description": "搜集可复现的 AI Agent 评测方法与可靠性实验；fixture 模式只使用明确标注的合成测试资料。",
                }
            )
            runs = asyncio.run(execute(settings, store, t["id"], count=2))
            verified = (
                len(runs) == 2
                and runs[0]["counters"]["new"] > 0
                and runs[1]["counters"]["new"] == 0
                and runs[1]["counters"]["duplicate"] > 0
            )
            emit(
                {
                    "mode": settings.mode,
                    "synthetic": settings.mode == "fixture",
                    "topic_id": t["id"],
                    "runs": runs,
                    "dedupe_verified": verified,
                    "data_dir": str(settings.data_dir),
                }
            )
            return 0 if verified and all(run["status"] != "failed" for run in runs) else 1
        runs = asyncio.run(execute(settings, store, args.topic_id))
        emit(runs[0])
        return 1 if runs[0]["status"] == "failed" else 0
    except (ValueError, KeyError, RuntimeError) as exc:
        # Configuration errors mention field names only; never dump settings or provider responses.
        print(f"TopicWatch: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("TopicWatch interrupted; the run can be resumed explicitly in the local UI.", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
