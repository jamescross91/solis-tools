#!/usr/bin/env python3
"""Exchange a Hypervolt account password for a refresh token, once.

    hypervolt-login --credentials ~/.local/state/solis-tools/hypervolt.json

Installed as the `hypervolt-login` command by Homebrew, and runnable directly
as `python3 hypervolt_login.py` from a source checkout. The SolisMenuBar app's
own sign-in form drives this exact command as a subprocess, piping the
password to its stdin, so the account password only ever passes through this
one short-lived process.

The password is entered interactively (never as a command-line argument, so
it never lands in shell history or a process listing) and used exactly once,
here. Only the resulting refresh token is written to the credentials file;
solis_poll.py's --hypervolt-enable reads that file at runtime and rotates the
refresh token itself as it expires, and never asks for the password again. If
the refresh token is ever revoked, re-run this command rather than expecting
the poller to recover on its own — that failure is deliberately not silent,
so control does not resume against a stale identity.

Re-running this command overwrites any charger ID already stored in the file
with a freshly discovered one, in case the account's charger has changed.
"""

from __future__ import annotations

import argparse
import getpass
import sys
import urllib.parse
from pathlib import Path
from typing import NoReturn

from hypervolt_client import (
    HypervoltAuthError,
    HypervoltClient,
    HypervoltCredentials,
    HypervoltError,
)


class LoginParser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        # argparse puts the program's name first, and the sign-in forms look
        # for a line that starts with "error: ".
        self.print_usage(sys.stderr)
        self.exit(2, f"error: {message}\n")


def login(
    email: str,
    password: str,
    *,
    timeout: float = 10.0,
    token_host: str = "kc.prod.hypervolt.co.uk",
    token_port: int = 443,
    use_tls: bool = True,
) -> HypervoltCredentials:
    body = urllib.parse.urlencode(
        {
            "client_id": "home-assistant",
            "grant_type": "password",
            "scope": "openid profile email offline_access",
            "username": email,
            "password": password,
        }
    ).encode("ascii")
    client = HypervoltClient(
        HypervoltCredentials(refresh_token=""),
        timeout=timeout,
        token_host=token_host,
        token_port=token_port,
        use_tls=use_tls,
    )
    refresh_token = client.token_request(body).get("refresh_token")
    if not isinstance(refresh_token, str) or not refresh_token:
        raise HypervoltAuthError("Hypervolt's login service sent a reply without a usable token")
    return HypervoltCredentials(refresh_token=refresh_token)


def credentials_path(value: str) -> Path:
    # Refresh tokens are JWTs. One pasted here is already in shell history by
    # the time this runs, so refuse it and never echo the value back.
    if value.startswith("eyJ"):
        raise argparse.ArgumentTypeError(
            "this looks like a token, not a file path. --credentials names the file to "
            "write; secrets are typed at the prompt and never go on the command line"
        )
    return Path(value)


def main() -> int:
    """However this ends, the reason is the last line, starting "error: "."""
    try:
        return sign_in()
    except KeyboardInterrupt:
        print("\nerror: cancelled", file=sys.stderr)
        return 130
    except EOFError:
        print("\nerror: no password was typed", file=sys.stderr)
        return 2
    except Exception as exc:
        # Only the kind: the text of a surprise could quote the password.
        print(f"\nerror: unexpected {type(exc).__name__}; nothing was saved", file=sys.stderr)
        return 1


def sign_in() -> int:
    parser = LoginParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument(
        "--credentials",
        type=credentials_path,
        required=True,
        help="file path to write the refresh token to (the password is typed at the prompt)",
    )
    parser.add_argument("--email", help="Hypervolt account email (prompted if omitted)")
    # end-to-end tests can redirect to a local fake_hypervolt.py instead of
    # Hypervolt's real cloud API, the same hidden flags solis_poll.py exposes.
    parser.add_argument("--token-host", default="kc.prod.hypervolt.co.uk", help=argparse.SUPPRESS)
    parser.add_argument("--token-port", type=int, default=443, help=argparse.SUPPRESS)
    parser.add_argument("--api-host", default="api.hypervolt.co.uk", help=argparse.SUPPRESS)
    parser.add_argument("--api-port", type=int, default=443, help=argparse.SUPPRESS)
    parser.add_argument("--insecure", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()

    email = args.email or input("Hypervolt account email: ").strip()
    password = getpass.getpass("Hypervolt account password (not shown): ")
    if not email or not password:
        print("error: both an email and a password are required", file=sys.stderr)
        return 2

    try:
        credentials = login(
            email,
            password,
            token_host=args.token_host,
            token_port=args.token_port,
            use_tls=not args.insecure,
        )
        HypervoltClient(
            credentials,
            token_host=args.token_host,
            token_port=args.token_port,
            api_host=args.api_host,
            api_port=args.api_port,
            use_tls=not args.insecure,
        ).discover_charger_id()
    except HypervoltError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    try:
        credentials.save(args.credentials)
    except OSError as exc:
        print(
            f"error: cannot write {args.credentials}: {exc.strerror or type(exc).__name__}",
            file=sys.stderr,
        )
        return 1
    print(
        f"Saved a Hypervolt refresh token for charger {credentials.charger_id} to {args.credentials}"
    )
    print("The password was not stored. Re-run this script if the refresh token is ever revoked.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
