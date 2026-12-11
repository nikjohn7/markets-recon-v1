"""Start the dashboard: `python -m marketsrecon.app --data-dir DIR [--host 127.0.0.1] [--port 8000]`."""
from __future__ import annotations

import argparse
import ipaddress
import sys
from pathlib import Path


def _checkout_root() -> Path | None:
    """The source checkout that holds this package, if it runs from one."""
    for candidate in Path(__file__).resolve().parents:
        if (candidate / "pyproject.toml").is_file() and (candidate / ".git").exists():
            return candidate
    return None


def _loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m marketsrecon.app",
        description="Run the Markets Recon dashboard. It has no login; keep it on localhost.",
    )
    parser.add_argument("--data-dir", type=Path, required=True,
                        help="private folder outside the checkout for uploads, jobs, approvals and the registry")
    parser.add_argument("--host", default="127.0.0.1", help="address to listen on (default 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8000, help="port to listen on (default 8000)")
    parser.add_argument("--allowed-host", action="append", default=[], metavar="NAME",
                        help="extra host name that requests may use; repeat for more")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    data_dir = args.data_dir.expanduser().absolute()
    checkout = _checkout_root()
    resolved = data_dir.resolve()
    if checkout is not None and (resolved == checkout or resolved.is_relative_to(checkout)):
        print("error: --data-dir must be outside the source checkout", file=sys.stderr)
        return 2
    if data_dir.exists() and not data_dir.is_dir():
        print("error: --data-dir must be a directory", file=sys.stderr)
        return 2
    data_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    if not _loopback(args.host):
        print(f"warning: listening on {args.host}. The dashboard has no login; anyone who can reach this "
              "address can run batches.", file=sys.stderr)

    import uvicorn

    from marketsrecon.app.server import create_app

    hosts = list(args.allowed_host)
    if args.host not in {"0.0.0.0", "::"}:
        hosts.append(args.host)
    app = create_app(data_dir, allowed_hosts=hosts)
    uvicorn.run(app, host=args.host, port=args.port, log_level="info", proxy_headers=False, server_header=False)
    return 0


if __name__ == "__main__":
    sys.exit(main())
