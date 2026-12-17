"""Local diagnostic for MCP STDIO. All handlers return synthetic results."""

import asyncio
from datetime import timedelta
import faulthandler
import logging
import os
from pathlib import Path
import sys
import time


ROOT = Path(__file__).resolve().parents[2]
V13 = ROOT / "week14"


def serve(mode, folder):
    from week14 import design_tool_server as server

    def mark(stage):
        with (folder / f"{mode}.markers.txt").open("a", encoding="utf-8") as markers:
            markers.write(f"{time.time():.6f} {stage}\n")

    def pretend(*_args):
        mark("dispatch entered")
        sys.path.insert(0, str(V13))
        if mode.startswith("imports"):
            import design_review
            mark("design_review imported")
            import component_assembly
            mark("component_assembly imported")
        if mode.startswith("fileno"):
            sys.stdin.fileno()
            mark("stdin fileno returned")
        if mode.startswith("isatty"):
            sys.stdin.isatty()
            mark("stdin isatty returned")
        mark("return fake result")
        return {"status": "PASS", "fixture": True}

    if mode.endswith("-plain"):
        logging.basicConfig(level=logging.INFO, stream=sys.stderr)
    server.dispatch = pretend
    mark("before run")
    with (folder / f"{mode}.stack.txt").open("wb") as stack:
        faulthandler.dump_traceback_later(3, file=stack)
        try:
            if mode.endswith("-fixed"):
                server.serve_stdio(folder)
            elif mode.endswith("-unbuffered"):
                from io import TextIOWrapper
                import anyio
                from mcp.server.stdio import stdio_server

                transport = server.create_server(folder)
                lowlevel = transport._mcp_server

                async def run_unbuffered():
                    with open(sys.stdin.fileno(), "rb", buffering=0, closefd=False) as raw:
                        stdio = anyio.wrap_file(TextIOWrapper(raw, encoding="utf-8", errors="replace"))
                        async with stdio_server(stdin=stdio) as (read_stream, write_stream):
                            await lowlevel.run(read_stream, write_stream, lowlevel.create_initialization_options())

                anyio.run(run_unbuffered)
            else:
                server.create_server(folder).run(transport="stdio")
        finally:
            faulthandler.cancel_dump_traceback_later()


async def call(mode, folder):
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    env_names = ("COMSPEC", "TEMP", "TMP", "LOCALAPPDATA", "APPDATA", "SYSTEMROOT", "USERPROFILE",
                 "HOMEDRIVE", "HOMEPATH", "ProgramFiles", "ProgramFiles(x86)")
    config = StdioServerParameters(
        command=sys.executable,
        args=["-X", "utf8", "-B", "-m", "week14.tests._mcp_stdio_diagnostic", mode, str(folder)],
        cwd=ROOT, env={key: os.environ[key] for key in env_names if key in os.environ},
    )
    with (folder / f"{mode}.stderr.txt").open("w", encoding="utf-8") as stderr:
        try:
            async with stdio_client(config, errlog=stderr) as (reader, writer):
                async with ClientSession(reader, writer, read_timeout_seconds=timedelta(seconds=6)) as session:
                    await session.initialize()
                    started = time.time()
                    result = await session.call_tool("parse", arguments={"sources": "synthetic", "attempt": 1})
                    print(mode, started, time.time(), result.structuredContent, result.content)
        except Exception as exc:
            print(mode, started, time.time(), repr(exc))


if __name__ == "__main__":
    mode, target = sys.argv[1:]
    folder = Path(target).resolve()
    if mode == "client":
        folder.mkdir(exist_ok=True)

        async def main():
            await asyncio.gather(*(call(case, folder) for case in (
                "imports-fixed", "imports-unbuffered", "imports"
            )))

        asyncio.run(main())
    else:
        serve(mode, folder)
