"""`rem-portal` CLI for the VPS field relay."""

from __future__ import annotations

import argparse


def cmd_run(args: argparse.Namespace) -> None:
    import uvicorn

    uvicorn.run(
        "portal.app:create_app",
        factory=True,
        host=args.host,
        port=args.port,
        proxy_headers=False,  # client IP handling is PORTAL_TRUST_PROXY_HEADERS
    )


def cmd_init_db(args: argparse.Namespace) -> None:
    from portal.config import get_settings
    from portal.db import init_db, make_engine

    init_db(make_engine(get_settings().DATABASE_URL))
    print("Portal database is ready.")


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="rem-portal", description="RadioEventManager field relay")
    sub = parser.add_subparsers(dest="cmd", required=True)
    p_run = sub.add_parser("run", help="run the relay web server")
    p_run.add_argument("--host", default="127.0.0.1")
    p_run.add_argument("--port", type=int, default=8090)
    p_run.set_defaults(func=cmd_run)
    p_init = sub.add_parser("init-db", help="create the portal database tables")
    p_init.set_defaults(func=cmd_init_db)
    args = parser.parse_args(argv)
    args.func(args)


if __name__ == "__main__":
    main()
