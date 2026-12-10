"""Run the server: DPP_PASSWORD=... python -m dpp.server

The admin password comes from DPP_PASSWORD, or from the file DPP_PASSWORD_FILE names
(how the systemd service passes it; see scripts/setup_server.sh).
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from waitress import serve

from . import create_app, read_version


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", type=Path, default=Path("data/server.sqlite3"))
    parser.add_argument("--rom", type=Path, default=Path("pokemon-firered.gba"), help="the game ROM, for Pokémon icons")
    parser.add_argument("--host", default="127.0.0.1", help="address to listen on; 0.0.0.0 for all interfaces")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument(
        "--update-dir",
        type=Path,
        help="let the admin page ask for updates by creating update-requested here (see scripts/setup_server.sh)",
    )
    args = parser.parse_args()

    password = os.environ.get("DPP_PASSWORD")
    if not password and os.environ.get("DPP_PASSWORD_FILE"):
        password = Path(os.environ["DPP_PASSWORD_FILE"]).read_text().rstrip("\n")
    if not password:
        sys.exit("Set the admin password in DPP_PASSWORD, or name a file holding it in DPP_PASSWORD_FILE.")
    args.database.parent.mkdir(parents=True, exist_ok=True)
    rom = args.rom if args.rom.exists() else None
    if rom is None:
        print(f"no ROM at {args.rom}: the admin page will show party names instead of icons")
    print(f"listening on http://{args.host}:{args.port}, database {args.database}")
    version = read_version(Path(__file__).resolve().parent.parent.parent)
    app = create_app(args.database, password, rom, version, args.update_dir)
    serve(app, host=args.host, port=args.port)


if __name__ == "__main__":
    main()
