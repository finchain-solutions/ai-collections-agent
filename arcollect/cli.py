"""Command line: arcollect {demo, serve, run-dunning, inbound, import-csv, pending, audit-verify, keygen}."""
import argparse
import json
import logging
import os
import secrets
import sys
import threading

from . import __version__


def _collector(args):
    from .config import build, load
    return build(load(args.config))


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="arcollect", description="AI accounts-receivable collections agent")
    parser.add_argument("--version", action="version", version=__version__)
    sub = parser.add_subparsers(dest="command", required=True)

    demo = sub.add_parser("demo", help="two weeks of collections, offline, in a few seconds")
    demo.add_argument("--claude", action="store_true", help="use Claude instead of the rules engine")
    demo.add_argument("--html", metavar="FILE", help="save a sample reminder email as HTML")

    for name, text in (("serve", "run the HTTP server and the reminder loop"),
                       ("run-dunning", "send due reminders once (for cron)"),
                       ("pending", "list actions waiting for a person"),
                       ("audit-verify", "check the audit log's hash chain")):
        p = sub.add_parser(name, help=text)
        p.add_argument("--config", required=True)
    inbound = sub.add_parser("inbound", help="process one reply from an .eml file (or - for stdin)")
    inbound.add_argument("--config", required=True)
    inbound.add_argument("file")
    imp = sub.add_parser("import-csv", help="import open invoices from a CSV export")
    imp.add_argument("--config", required=True)
    imp.add_argument("file")
    sub.add_parser("keygen", help="print fresh secrets for the environment variables")

    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", stream=sys.stderr)

    if args.command == "demo":
        from .demo import run
        run(use_claude=args.claude, html_out=args.html)
        return 0
    if args.command == "keygen":
        for name in ("ARCOLLECT_LINK_SECRET", "ARCOLLECT_ADMIN_KEY", "ARCOLLECT_INBOUND_KEY"):
            print(f"{name}={secrets.token_urlsafe(32)}")
        return 0

    collector = _collector(args)
    if args.command == "run-dunning":
        print(json.dumps(collector.run_dunning(), indent=1))
    elif args.command == "pending":
        print(json.dumps(collector.pending(), indent=1, ensure_ascii=False))
    elif args.command == "audit-verify":
        result = collector.store.verify_audit()
        print(json.dumps(result, indent=1))
        return 0 if result["ok"] else 1
    elif args.command == "inbound":
        raw = sys.stdin.buffer.read() if args.file == "-" else open(args.file, "rb").read()
        print(json.dumps(collector.handle_inbound(raw), indent=1, ensure_ascii=False, default=str))
    elif args.command == "import-csv":
        print(f"Imported {collector.import_csv(args.file)} invoices")
    elif args.command == "serve":
        from .api import make_server
        from .config import load
        cfg = load(args.config)
        interval = float(cfg.get("dunning_interval_minutes", 15)) * 60
        stop = threading.Event()

        def loop():
            while not stop.wait(interval):
                try:
                    sent = collector.run_dunning()
                    if sent:
                        logging.info("dunning: sent %d reminders", len(sent))
                except Exception:  # keep the loop alive; the next pass retries
                    logging.exception("dunning pass failed")

        threading.Thread(target=loop, daemon=True).start()
        server = make_server(collector, cfg.get("host", "127.0.0.1"), int(cfg.get("port", 8090)),
                             os.environ.get("ARCOLLECT_ADMIN_KEY", ""), os.environ.get("ARCOLLECT_INBOUND_KEY", ""))
        logging.info("listening on http://%s:%s", *server.server_address[:2])
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            stop.set()
    return 0
