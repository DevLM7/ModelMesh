import argparse
import asyncio
import json
import os
import sys
from pathlib import Path
from urllib.parse import quote

import httpx

from .sdk import ModelMesh, ModelMeshError


async def execute(args: argparse.Namespace) -> None:
    async with ModelMesh(
        args.url, os.getenv("MM_API_KEY", ""), os.getenv("MM_SESSION", ""), args.timeout
    ) as client:
        if args.command == "health":
            result = await client.request("/ready" if args.ready else "/health")
        elif args.command == "models":
            result = await client.models()
        elif args.command == "providers":
            result = await client.request("/admin/providers")
        elif args.command == "routing":
            result = await client.inspect(args.id)
        elif args.command == "benchmark":
            if args.action == "run":
                options = (
                    json.loads(Path(args.config).read_text(encoding="utf-8")) if args.config else {}
                )
                result = await client.request("/admin/benchmarks", "POST", json=options)
            else:
                result = await client.request("/admin/benchmarks/" + quote(args.id, safe=""))
        elif args.command == "chat":
            messages = [{"role": "user", "content": args.prompt}]
            options = {
                "max_tokens": args.max_tokens,
                "mesh": {"private": args.private, "cache": args.cache},
            }
            if args.stream:
                async for frame in client.stream(args.model, messages, **options):
                    for choice in frame.get("choices", []):
                        print(choice["delta"].get("content") or "", end="", flush=True)
                print()
                return
            result = await client.chat(args.model, messages, **options)
        else:
            raise ValueError("Unknown command")
        print(json.dumps(result, indent=2, ensure_ascii=False))


def main() -> None:
    parser = argparse.ArgumentParser(prog="modelmesh", description="Operate a ModelMesh gateway.")
    parser.add_argument("--url", default=os.getenv("MM_URL", "http://127.0.0.1:8000"))
    parser.add_argument("--timeout", type=float, default=65)
    commands = parser.add_subparsers(dest="command", required=True)
    serve = commands.add_parser("serve", help="Start the gateway after running its migrations")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8000)
    commands.add_parser("migrate", help="Apply database migrations")
    commands.add_parser("health", help="Check the gateway").add_argument(
        "--ready", action="store_true"
    )
    for command in ("models", "providers"):
        commands.add_parser(command).add_subparsers(dest="action", required=True).add_parser("list")
    chat = commands.add_parser("chat", help="Send a chat completion")
    chat.add_argument("prompt")
    chat.add_argument("--model", default="auto")
    chat.add_argument("--max-tokens", type=int, default=256)
    chat.add_argument("--stream", action="store_true")
    chat.add_argument("--private", action="store_true")
    chat.add_argument("--cache", action="store_true")
    inspect = (
        commands.add_parser("routing")
        .add_subparsers(dest="action", required=True)
        .add_parser("inspect")
    )
    inspect.add_argument("id")
    actions = commands.add_parser("benchmark").add_subparsers(dest="action", required=True)
    actions.add_parser("run").add_argument("--config", help="JSON experiment configuration")
    actions.add_parser("results").add_argument("id")
    args = parser.parse_args()
    try:
        if args.command == "migrate":
            from alembic import command as alembic_command
            from alembic.config import Config

            config = Config()
            config.set_main_option("script_location", "modelmesh:migrations")
            alembic_command.upgrade(config, "head")
        elif args.command == "serve":
            import logging

            import uvicorn

            logger = logging.getLogger("modelmesh")
            handler = logging.StreamHandler()
            handler.setFormatter(logging.Formatter("%(message)s"))
            logger.addHandler(handler)
            logger.setLevel(logging.INFO)
            logger.propagate = False
            uvicorn.run(
                "modelmesh.app:create_app",
                factory=True,
                host=args.host,
                port=args.port,
                proxy_headers=False,
                limit_concurrency=1024,
                timeout_graceful_shutdown=65,
            )
        else:
            asyncio.run(execute(args))
    except (ModelMeshError, httpx.HTTPError, ValueError, OSError) as exc:
        print(str(exc), file=sys.stderr)
        raise SystemExit(1) from exc


if __name__ == "__main__":
    main()
