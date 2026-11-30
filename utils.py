import getpass
import logging
import os
import pickle
import shutil
import sys
from configparser import ConfigParser
from decimal import Decimal
from importlib.resources import as_file, files
from typing import Any, Self

from tastytrade import Account, Session
from ttcli import TOKEN_PATH, VERSION
from ttcli.utils import (
    CONTEXT_SETTINGS,
    ZERO,
    RenewableSession as _TTCLIRenewableSession,
    config_path,
    gather,
    get_confirmation,
    is_monthly,
    listen_events,
    print_error,
    print_warning,
    round_to_tick_size,
    round_to_width,
)

logger = logging.getLogger(__name__)


def conditional_color(
    value: Decimal, dollars: bool = True, percent: bool = False, round: bool = True
) -> str:
    d = "$" if dollars else ""
    p = "%" if percent else ""
    if round:
        return (
            f"[red]-{d}{abs(value):.2f}{p}[/red]"
            if value < 0
            else f"[green]{d}{value:.2f}{p}[/green]"
        )
    return f"[red]-{d}{abs(value)}{p}[/red]" if value < 0 else f"[green]{d}{value}{p}[/green]"


def ensure_ttcli_config() -> None:
    """Create the default ~/.config/ttcli/ttcli.cfg if it does not exist yet."""
    if os.path.exists(config_path):
        return
    data_file = files("ttcli.data").joinpath("ttcli.cfg")
    with as_file(data_file) as template_path:
        os.makedirs(os.path.dirname(config_path), exist_ok=True)
        shutil.copyfile(template_path, config_path)


def _save_oauth_to_config(config: ConfigParser, secret: str, refresh: str) -> None:
    if not config.has_section("general"):
        config.add_section("general")
    config.set("general", "client_secret", secret)
    config.set("general", "refresh_token", refresh)
    os.makedirs(os.path.dirname(config_path), exist_ok=True)
    with open(config_path, "w") as f:
        config.write(f)
    os.chmod(config_path, 0o600)


class RenewableSession(_TTCLIRenewableSession):
    """
    Async-initialized Tastytrade OAuth2 session compatible with tastytrade >= 12.x
    and tastytrade-cli >= 1.x.

    Credentials resolution order:
      1. Explicit `provider_secret` / `refresh_token` arguments
      2. Environment variables `TT_SECRET` and `TT_REFRESH`
      3. `~/.config/ttcli/ttcli.cfg` `[general]` (`client_secret` / `refresh_token`)
      4. Interactive prompt (when running in a TTY)
    """

    def __init__(
        self,
        provider_secret: str | None = None,
        refresh_token: str | None = None,
        is_test: bool = False,
        **client_kwargs: Any,
    ):
        ensure_ttcli_config()
        self.config = ConfigParser()
        self.config.read(config_path)

        secret = (
            provider_secret
            or os.getenv("TT_SECRET")
            or self.config.get("general", "client_secret", fallback=None)
        )
        refresh = (
            refresh_token
            or os.getenv("TT_REFRESH")
            or self.config.get("general", "refresh_token", fallback=None)
        )

        if not secret or not refresh:
            if not sys.stdin.isatty():
                raise RuntimeError(
                    "Tastytrade OAuth credentials not found. Set TT_SECRET and TT_REFRESH "
                    f"environment variables or configure client_secret / refresh_token in {config_path}."
                )
            print_warning(
                "Tastytrade now uses OAuth2 (client_secret + refresh_token) instead of username/password."
            )
            print(
                "Generate credentials at my.tastytrade.com -> Manage -> My Profile -> API -> OAuth Applications."
            )
            if not secret:
                secret = getpass.getpass("Client Secret: ").strip()
            if not refresh:
                refresh = getpass.getpass("Refresh Token: ").strip()
            if not secret or not refresh:
                raise RuntimeError("Both client_secret and refresh_token are required.")
            if get_confirmation(f"Save credentials to {config_path}? [Y/n]: ", default=True):
                _save_oauth_to_config(self.config, secret, refresh)
                print(f"Saved OAuth credentials to {config_path} (mode 0600).")

        Session.__init__(self, secret, refresh, is_test=is_test, **client_kwargs)

    async def __ainit__(self) -> Self:
        token_path = os.path.join(os.path.expanduser("~"), f"{TOKEN_PATH}.v{VERSION}")
        if os.path.exists(token_path):
            try:
                with open(token_path, "rb") as f:
                    data = pickle.load(f)
                cached = self.deserialize(data)
                if (
                    cached.provider_secret == self.provider_secret
                    and cached.refresh_token == self.refresh_token
                    and cached.is_test == self.is_test
                ):
                    logger.debug("Logged in with cached session.")
                    return cached
            except Exception as exc:
                logger.debug("Ignoring stale/invalid cached session: %s", exc)

        accounts = await Account.get(self)
        self.accounts = [acc for acc in accounts if not acc.is_closed]
        os.makedirs(os.path.dirname(token_path), exist_ok=True)
        with open(token_path, "wb") as f:
            pickle.dump(self.serialize(), f)
        logger.debug("Logged in with new session, cached for next login.")
        return self

    def get_account(self, account_number: str | None = None) -> Account:
        """
        Select an open Tastytrade account by explicit argument, TT_ACCOUNT env var,
        ttcli.cfg default-account, or interactive prompt.
        """
        target = (
            account_number
            or os.getenv("TT_ACCOUNT")
            or self.config.get("general", "default-account", fallback=None)
        )
        if target:
            target = target.strip()
            try:
                return next(a for a in self.accounts if a.account_number == target)
            except StopIteration:
                print_warning(
                    f"Configured account '{target}' not found among open accounts."
                )

        if len(self.accounts) == 1:
            return self.accounts[0]

        for i, acc in enumerate(self.accounts):
            suffix = " (default)" if i == 0 else ""
            print(f"{i + 1}) {acc.account_number} {acc.nickname}{suffix}")
        choice = 0
        while choice not in range(1, len(self.accounts) + 1):
            try:
                raw = input("Please choose an account: ")
                choice = int(raw)
            except ValueError:
                return self.accounts[0]
        return self.accounts[choice - 1]
