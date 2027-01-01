"""The `corp` command."""
from __future__ import annotations

import argparse
import getpass
import json
import os
import sys
from pathlib import Path

from . import __version__
from .config import ServerConfig


def ask_password(confirm: bool = False) -> str:
    if value := os.environ.get("CORP_PASSWORD"):
        return value
    password = getpass.getpass("Password: ")
    if confirm and getpass.getpass("Repeat password: ") != password:
        sys.exit("The passwords do not match")
    return password


def make_server(args):
    from .server import CorpServer
    return CorpServer(ServerConfig.load(args.data))


def add_account(server, username, password, **values):
    from pydantic import ValidationError

    from .server.core import ApiError
    try:
        server.add_user(username, password, **values)
    except ValidationError as e:
        sys.exit("\n".join(f"{x['loc'][0]}: {x['msg']}" for x in e.errors()))
    except ApiError as e:
        sys.exit(str(e))


def cmd_init(args):
    config = ServerConfig.load(args.data, server_name=args.name, port=args.port, tls=False if args.no_tls else None)
    config.data_dir.mkdir(parents=True, exist_ok=True)
    file = config.data_dir / "corp.toml"
    if not file.exists():
        file.write_text(config.to_toml(), "utf-8")
    from .server import CorpServer
    server = CorpServer(config)
    server.prepare_tls()
    if not server.has_admin():
        print(f"Creating administrator '{args.admin}' (password: at least 8 characters)")
        add_account(server, args.admin, ask_password(confirm=True), full_name="Administrator", role="admin")
    print(f"Ready. Configuration: {file.resolve()}")
    if config.tls:
        from .server.security import certificate_fingerprint
        print(f"Certificate:  {config.cert_path.resolve()}\nFingerprint:  {certificate_fingerprint(config.cert_path)}")
    print(f"Start the server with:  corp --data \"{args.data or config.data_dir}\" serve")


def cmd_serve(args):
    server = make_server(args)
    if not server.has_admin():
        sys.exit("There is no administrator yet. Run `corp init` first.")
    c = server.config
    from .server.security import local_addresses
    scheme = "https" if c.tls else "http"
    for address in local_addresses() if c.host == "0.0.0.0" else [c.host]:
        print(f"  {scheme}://{address}:{c.port}/admin/   administration\n"
              f"  {scheme}://{address}:{c.port}/wall/    video wall")
    if not c.tls:
        print("WARNING: TLS is off. Passwords and messages cross the network unencrypted.")
    server.run()


def cmd_add_user(args):
    add_account(make_server(args), args.username, ask_password(confirm=True), full_name=args.full_name or "",
                role=args.role)
    print(f"Created {args.username}")


def cmd_backup(args):
    from .server.maintenance import create_backup
    print(create_backup(make_server(args).core).resolve())


def cmd_restore(args):
    from .server.maintenance import restore_backup
    config = ServerConfig.load(args.data)
    if not config.db_url.startswith("sqlite:///"):
        sys.exit("Restore covers SQLite. Use pg_restore for PostgreSQL.")
    if not Path(args.file).is_file():
        sys.exit(f"No such file: {args.file}")
    if not args.yes and input("Stop the server first. Replace the current database? [y/N] ").lower() != "y":
        sys.exit("Nothing was changed")
    try:
        kept = restore_backup(Path(config.db_url[len("sqlite:///"):]), Path(args.file))
    except Exception as e:
        sys.exit(f"Not restored: {e}")
    print("Restored." + (f" The previous database was kept as {kept}" if kept else ""))


def cmd_discover(args):
    from .discovery import discover
    servers = discover(args.timeout)
    for s in servers:
        print(f"{s['name']}  {s['url']}  {s['fingerprint']}")
    if not servers:
        sys.exit("No CORP server answered on this network")


def open_client(args):
    from .client import CorpClient
    if not args.server:
        sys.exit("Give the server address with --server (or CORP_SERVER); `corp discover` lists servers")
    client = CorpClient(args.server, os.environ.get("CORP_TOKEN"), ca_file=args.ca_file, fingerprint=args.fingerprint)
    if not client.token:
        client.login(args.user or input("Username: "), ask_password())
    return client


def cmd_send(args):
    with open_client(args) as client:
        m = client.send_message(args.text, user=args.to, department=args.department, group=args.group,
                                office=args.office, priority=args.priority)
        print(f"Sent message {m['id']}" + (" (some words were removed)" if m["moderation"] else ""))


def cmd_announce(args):
    with open_client(args) as client:
        a = client.announce(args.title, args.body, departments=args.department or [], priority=args.priority)
        print(f"Announcement {a['id']} published")


def cmd_request(args):
    with open_client(args) as client:
        r = client.create_request(args.title, args.description, department=args.department, assignee=args.to,
                                  priority=args.priority)
        print(f"Created {r['number']}")


def cmd_listen(args):
    with open_client(args) as client:
        client.me()
        client.on("*", lambda e: print(json.dumps(e, ensure_ascii=False), flush=True))
        try:
            client.run_forever()
        except KeyboardInterrupt:
            pass


def cmd_desktop(_args):
    from .desktop.app import main as desktop
    return desktop()


def main(argv=None):
    parser = argparse.ArgumentParser(prog="corp", description="Communication, Operations & Request Platform")
    parser.add_argument("--version", action="version", version=f"CORP {__version__}")
    parser.add_argument("--data", help="server data folder (default: corp-data, or CORP_DATA_DIR)")
    commands = parser.add_subparsers(dest="command", required=True)

    def command(name, func, help_):
        p = commands.add_parser(name, help=help_)
        p.set_defaults(func=func)
        return p

    p = command("init", cmd_init, "set up a server: configuration, certificate and administrator")
    p.add_argument("--admin", default="admin")
    p.add_argument("--name", help="name shown to clients")
    p.add_argument("--port", type=int)
    p.add_argument("--no-tls", action="store_true")
    command("serve", cmd_serve, "run the server")
    p = command("add-user", cmd_add_user, "create an account")
    p.add_argument("username")
    p.add_argument("--full-name")
    p.add_argument("--role", choices=["employee", "manager", "admin"], default="employee")
    command("backup", cmd_backup, "back up the database (safe while the server runs)")
    p = command("restore", cmd_restore, "restore a backup (stop the server first)")
    p.add_argument("file")
    p.add_argument("--yes", action="store_true")
    p = command("discover", cmd_discover, "find servers on this network")
    p.add_argument("--timeout", type=float, default=2)
    command("desktop", cmd_desktop, "open the desktop client")

    def client_command(name, func, help_):
        p = command(name, func, help_)
        p.add_argument("--server", default=os.environ.get("CORP_SERVER"))
        p.add_argument("--user", default=os.environ.get("CORP_USER"))
        p.add_argument("--ca-file", default=os.environ.get("CORP_CA_FILE"))
        p.add_argument("--fingerprint", default=os.environ.get("CORP_FINGERPRINT"))
        return p
    priority = {"choices": ["normal", "urgent", "critical"], "default": "normal"}
    p = client_command("send", cmd_send, "send a message")
    p.add_argument("text")
    target = p.add_mutually_exclusive_group(required=True)
    target.add_argument("--to", help="username")
    target.add_argument("--department")
    target.add_argument("--group")
    target.add_argument("--office", action="store_true")
    p.add_argument("--priority", **priority)
    p = client_command("announce", cmd_announce, "publish an announcement")
    p.add_argument("title")
    p.add_argument("body", nargs="?", default="")
    p.add_argument("--department", action="append")
    p.add_argument("--priority", **priority)
    p = client_command("request", cmd_request, "create a request")
    p.add_argument("title")
    p.add_argument("description", nargs="?", default="")
    p.add_argument("--department")
    p.add_argument("--to", help="username")
    p.add_argument("--priority", **priority)
    client_command("listen", cmd_listen, "print live events as JSON lines")

    args = parser.parse_args(argv)
    from .client import CorpError
    try:
        return args.func(args)
    except CorpError as e:
        sys.exit(f"Error: {e}")


if __name__ == "__main__":
    sys.exit(main())
