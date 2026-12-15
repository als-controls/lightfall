"""Saved Keycloak sign-in cookies behind the login dialog's "Continue as <name>".

The embedded login window runs on an in-memory browser profile, so sign-in
cookies vanish when Lightfall exits and every launch asks for a password
again. After a successful embedded login the provider saves every cookie that
login collected -- Keycloak's own SSO cookies and those of the brokered
sign-in service behind it (login.lbl.gov for "LBL Login", or ORCID) -- with
the name of the person and the alias of the identity provider they used. The
next login dialog then offers "Continue as <name>": choosing it puts the
cookies back into the login window and asks Keycloak to go straight to that
identity provider (``kc_idp_hint``). While Keycloak's session lives it
finishes at once; after that, the upstream service's longer-lived sign-in
finishes it, still without a password.

The upstream cookie is the person's sign-on for every site that service
serves, not only Lightfall; the facility accepted that trade-off for shared
beamline accounts.

Resuming is always an explicit click; "Sign in as someone else" never loads
these cookies. It is not offered once the Lightfall session that saved them has
run out (``session_valid_until``, kept current by ``SessionManager``): after the
inactivity limit, or a required re-login, a password is needed again, whether
Lightfall was left running or restarted. Logout deletes the file. Beamline machines usually share one OS
account, so the cookies are only as private as that account's app-data folder;
the facility can switch the feature off with the ``keycloak_resume_session``
preference.

No tokens are stored: the file holds the browser cookies only, and Lightfall
still goes through the normal authorization-code flow on every launch.
"""

from __future__ import annotations

import contextlib
import json
import os
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path

from loguru import logger

STASH_FILENAME = "keycloak-sso.json"
RESUME_SETTING_KEY = "keycloak_resume_session"
DEFAULT_RESUME_ENABLED = True


@dataclass
class SsoStash:
    """Keycloak SSO cookies saved for one person on one realm.

    Attributes:
        issuer: ``<server_url>/realms/<realm>``; a stash from another realm or
            server is ignored.
        username: Keycloak ``preferred_username`` of the person who signed in.
        display_name: Name shown on the "Continue as" button.
        cookies: Raw ``Set-Cookie`` strings
            (``QNetworkCookie.toRawForm(Full)``) collected by the login.
        saved_at: Unix time the stash was written.
        identity_provider: Keycloak identity-provider alias the person signed
            in through (e.g. ``lbl-idp``), "" if unknown or Keycloak itself.
        session_valid_until: Unix time the Lightfall session of this sign-in runs
            out (it moves with activity); None if not recorded.
    """

    issuer: str
    username: str
    display_name: str
    cookies: list[str]
    saved_at: float = field(default_factory=time.time)
    identity_provider: str = ""
    session_valid_until: float | None = None

    @property
    def session_lapsed(self) -> bool:
        """Whether the Lightfall session behind this sign-in has run out."""
        return self.session_valid_until is not None and time.time() > self.session_valid_until

    @property
    def label_name(self) -> str:
        """The name to show the user: display name, else username."""
        return self.display_name or self.username


def stash_path() -> Path:
    """Where the stash lives: the per-account Lightfall config directory."""
    from lightfall_utils.config.manager import _user_config_dir

    return _user_config_dir("ncs") / STASH_FILENAME


def resume_enabled() -> bool:
    """Whether "Continue as <name>" is switched on (preference, default on)."""
    try:
        from lightfall.ui.preferences.manager import PreferencesManager

        value = PreferencesManager.get_instance().get(
            RESUME_SETTING_KEY, DEFAULT_RESUME_ENABLED
        )
    except Exception as e:  # preferences unavailable (headless tools, tests)
        logger.debug("resume preference unavailable, using default: {}", e)
        return DEFAULT_RESUME_ENABLED
    return bool(value) if value is not None else DEFAULT_RESUME_ENABLED


def load_stash(issuer: str, path: Path | None = None) -> SsoStash | None:
    """Return the saved stash for ``issuer``, or None if absent or unusable."""
    stash = _read(path or stash_path())
    if stash is None or stash.issuer != issuer or not stash.cookies:
        return None
    return stash


def _read(path: Path) -> SsoStash | None:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as e:
        logger.warning("Ignoring unreadable Keycloak sign-in stash {}: {}", path, e)
        return None
    try:
        stash = SsoStash(
            issuer=str(raw["issuer"]),
            username=str(raw["username"]),
            display_name=str(raw.get("display_name", "")),
            cookies=[str(c) for c in raw["cookies"]],
            saved_at=float(raw.get("saved_at", 0.0)),
            identity_provider=str(raw.get("identity_provider", "")),
            session_valid_until=(
                float(raw["session_valid_until"])
                if raw.get("session_valid_until") is not None else None
            ),
        )
    except (KeyError, TypeError, ValueError) as e:
        logger.warning("Ignoring malformed Keycloak sign-in stash {}: {}", path, e)
        return None
    return stash


def set_session_limit(username: str, valid_until: float, path: Path | None = None) -> None:
    """Record when ``username``'s Lightfall session runs out, if their sign-in is saved.

    "Continue as" is not offered after that time. Called at login and as activity
    moves the session's limit; does nothing when no stash for that person exists.
    """
    path = path or stash_path()
    try:
        stash = _read(path)
    except Exception as e:  # no config dir (headless tools, tests)
        logger.debug("Keycloak sign-in stash unavailable: {}", e)
        return
    if stash is None or stash.username != username:
        return
    stash.session_valid_until = valid_until
    save_stash(stash, path, quiet=True)


def save_stash(stash: SsoStash, path: Path | None = None, *, quiet: bool = False) -> None:
    """Write ``stash`` atomically, readable only by this account where possible."""
    path = path or stash_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        with contextlib.suppress(FileNotFoundError):
            tmp.unlink()
        # Owner-only from creation (POSIX); Windows ignores the mode bits.
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(asdict(stash), f)
        os.replace(tmp, path)
        if not quiet:
            logger.info("Saved Keycloak sign-in for '{}' (Continue as)", stash.username)
    except OSError as e:
        logger.warning("Could not save Keycloak sign-in stash {}: {}", path, e)
        with contextlib.suppress(OSError):
            tmp.unlink()


def clear_stash(path: Path | None = None) -> None:
    """Delete the stash, if any (logout, or the feature switched off)."""
    path = path or stash_path()
    try:
        path.unlink()
        logger.info("Cleared saved Keycloak sign-in")
    except FileNotFoundError:
        pass
    except OSError as e:
        logger.warning("Could not delete Keycloak sign-in stash {}: {}", path, e)
