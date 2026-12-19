import argparse
import json
import sys
from getpass import getpass

from pathlib import Path

from .config import Settings, hash_passphrase
from .db import Database
from .handover import parse_handover
from .materials import Materials
from .sync import DEFAULT_CONFIG, atomic_write, run_sync, sync_loop


def initialize(settings):
    for folder in (settings.data_dir, settings.courses_dir, settings.sync_config.parent):
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        with settings.sync_config.open("x", encoding="utf-8") as f:
            json.dump(DEFAULT_CONFIG, f, indent=2)
            f.write("\n")
    except FileExistsError:
        pass


def main(argv=None):
    parser = argparse.ArgumentParser(prog="zju-mcp-cli")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("init", help="Create directories and starter sync config")
    password = commands.add_parser("hash", help="Create an OAuth consent passphrase hash")
    password.add_argument("--stdin", action="store_true", help="Read one line from stdin")
    password.add_argument("--write", action="store_true", help="Replace the private hash file")
    commands.add_parser("index", help="Update the local search index")
    commands.add_parser("stats", help="Show database counts")
    imp = commands.add_parser("import-handover", help="Import historical learning events from Markdown or JSON")
    imp.add_argument("file", help="Path to handover file (or - for stdin)")
    imp.add_argument("--course", default="", help="Default course name when headings are omitted")
    imp.add_argument("--format", default="auto", choices=("auto", "json", "md"))
    sync = commands.add_parser("sync", help="Sync once")
    sync.add_argument("--course", default="", help="Exact name or ID (courseware only)")
    sync.add_argument("--days", type=int, choices=range(1, 366), metavar="1..365")
    for flag, key in (("ppt", "fetch_ppt"), ("transcript", "fetch_transcript"), ("index", "auto_index")):
        sync.add_argument("--no-" + flag, action="store_false", dest=key, default=None)
    commands.add_parser("sync-loop", help="Sync periodically until interrupted")
    args = parser.parse_args(argv)
    settings = Settings.from_env()
    if args.command == "init":
        initialize(settings)
        return
    if args.command == "hash":
        if args.stdin:
            password = sys.stdin.readline().rstrip("\r\n")
        else:
            password = getpass("Passphrase: ")
            if password != getpass("Repeat passphrase: "):
                parser.error("Passphrases do not match")
        try:
            encoded = hash_passphrase(password)
        except ValueError as exc:
            parser.error(str(exc))
        if args.write:
            atomic_write(settings.passphrase_hash_file, encoded + "\n")
        else:
            print(encoded)
        return

    db = Database(settings.db)
    if args.command == "sync-loop":
        return sync_loop(settings, db)
    if args.command == "sync":
        result = run_sync(
            settings,
            db,
            course=args.course,
            days=args.days,
            fetch_transcript=args.fetch_transcript,
            fetch_ppt=args.fetch_ppt,
            auto_index=args.auto_index,
        )
    elif args.command == "index":
        result = Materials(settings, db).index_all()
    elif args.command == "import-handover":
        raw = sys.stdin.read() if args.file == "-" else Path(args.file).read_text(encoding="utf-8")
        events = parse_handover(raw, default_course=args.course, fmt=args.format)
        result = db.import_learning_events(events)
    else:
        with db.connect() as con:
            result = {
                table: con.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
                for table in ("materials", "material_fts", "learning_events")
            }
            result["fts5"] = db.fts
    print(json.dumps(result, ensure_ascii=False))
    if args.command == "sync" and result["status"] not in ("ok", "busy"):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
