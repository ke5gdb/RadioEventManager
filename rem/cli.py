import argparse
import sys


def cmd_run(args: argparse.Namespace) -> None:
    import uvicorn

    uvicorn.run("rem.app:app", host=args.host, port=args.port, reload=args.reload)


def cmd_init_db(args: argparse.Namespace) -> None:
    from pathlib import Path

    from alembic import command
    from alembic.config import Config

    root = Path(__file__).resolve().parent.parent
    cfg = Config(str(root / "alembic.ini"))
    cfg.set_main_option("script_location", str(root / "migrations"))
    command.upgrade(cfg, "head")
    print("Database is up to date.")


def cmd_create_user(args: argparse.Namespace) -> None:
    import getpass

    from rem.db import get_sessionmaker
    from rem.services import users as user_svc
    from rem_shared.enums import Role

    password = getpass.getpass("Password: ")
    if password != getpass.getpass("Confirm password: "):
        print("Passwords do not match.", file=sys.stderr)
        raise SystemExit(1)
    try:
        with get_sessionmaker()() as session, session.begin():
            user = user_svc.create_user(session, args.callsign, password, Role(args.role))
            print(f"Created {user.role.value} {user.callsign}.")
    except user_svc.UserError as e:
        print(f"Error: {e}", file=sys.stderr)
        raise SystemExit(1) from e


def cmd_simulate(args: argparse.Namespace) -> None:
    """Run the web server with demo resources and simulated trackers (T14).

    The simulator runs inside the server process so its positions reach the browser over the
    same realtime bus as real ones.
    """
    import uvicorn
    from sqlalchemy import select

    from rem.app import create_app
    from rem.db import get_sessionmaker
    from rem.models import Event
    from rem.simulator import SimConfig, Simulator
    from rem_shared.enums import EventStatus

    with get_sessionmaker()() as session:
        event = session.scalar(select(Event).where(Event.id == args.event))
    if event is None:
        print(f"Error: event {args.event} does not exist.", file=sys.stderr)
        raise SystemExit(1)
    if event.status != EventStatus.ACTIVE:
        print(
            f"Error: event {event.id} ({event.name}) is not the active event, so the UI would "
            "not show the simulated positions. Activate it first (admin UI or "
            f"POST /api/events/{event.id}/activate).",
            file=sys.stderr,
        )
        raise SystemExit(1)
    sim = Simulator(
        SimConfig(
            event_id=event.id,
            interval_s=args.interval,
            speedup=args.speedup,
            card_every_min=args.card_every,
            seed=args.seed,
        )
    )
    print(f"Simulating on event {event.id} ({event.name}); Ctrl+C to stop.")
    uvicorn.run(create_app(simulator=sim), host=args.host, port=args.port)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="rem")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("run", help="Run the web server")
    p.add_argument("--host", default="0.0.0.0")
    p.add_argument("--port", type=int, default=8080)
    p.add_argument("--reload", action="store_true")
    p.set_defaults(func=cmd_run)

    p = sub.add_parser("init-db", help="Create/upgrade the database")
    p.set_defaults(func=cmd_init_db)

    p = sub.add_parser("create-user", help="Create a user")
    p.add_argument("--callsign", required=True)
    p.add_argument("--role", default="operator", choices=["admin", "operator"])
    p.set_defaults(func=cmd_create_user)

    p = sub.add_parser("simulate", help="Run the server with simulated demo trackers")
    p.add_argument("--event", type=int, required=True, help="id of the (active) event")
    p.add_argument("--host", default="0.0.0.0")
    p.add_argument("--port", type=int, default=8080)
    p.add_argument("--interval", type=float, default=5.0, help="seconds between reports")
    p.add_argument("--speedup", type=float, default=1.0, help="simulated time multiplier")
    p.add_argument(
        "--card-every",
        type=float,
        default=None,
        metavar="MIN",
        help="add a random SAG/assist card every MIN minutes",
    )
    p.add_argument("--seed", type=int, default=None)
    p.set_defaults(func=cmd_simulate)

    args = parser.parse_args(argv)
    args.func(args)


if __name__ == "__main__":
    main()
