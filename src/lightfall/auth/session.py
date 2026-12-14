"""Session management and user identity for NCS.

This module provides:
- User identity representation
- Session lifecycle management
- Offline mode handling
- Authentication state tracking
"""

from __future__ import annotations

import threading
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from enum import Enum, auto
from typing import TYPE_CHECKING, Any

from PySide6.QtCore import QObject, QTimer, Signal

from lightfall.auth.policy import Permission, PolicyEngine, Role
from lightfall.auth.service_key import MintedKey, mint_service_key, revoke_service_key
from lightfall.utils.logging import logger

if TYPE_CHECKING:
    from lightfall.auth.providers.base import AuthProvider


class AuthState(Enum):
    """Authentication state machine states."""

    UNAUTHENTICATED = auto()  # No user logged in
    AUTHENTICATING = auto()  # Auth in progress
    AUTHENTICATED = auto()  # Successfully authenticated
    OFFLINE = auto()  # Network unavailable, restricted mode
    ERROR = auto()  # Authentication error occurred


@dataclass
class User:
    """Represents an authenticated user.

    Attributes:
        username: Unique user identifier.
        display_name: Human-readable name.
        email: User email address.
        roles: Set of assigned roles.
        groups: Set of group memberships (from identity provider).
        attributes: Additional user attributes from the identity provider.
        authenticated_at: When authentication occurred.
        expires_at: When the session expires.
    """

    username: str
    display_name: str = ""
    email: str = ""
    roles: set[Role] = field(default_factory=lambda: {Role.GUEST})
    groups: set[str] = field(default_factory=set)
    attributes: dict[str, Any] = field(default_factory=dict)
    authenticated_at: datetime | None = None
    expires_at: datetime | None = None

    def __post_init__(self) -> None:
        """Set default display name if not provided."""
        if not self.display_name:
            self.display_name = self.username

    @property
    def is_expired(self) -> bool:
        """Check if the session has expired."""
        if self.expires_at is None:
            return False
        return datetime.now(UTC) > self.expires_at

    @property
    def highest_role(self) -> Role:
        """Get the user's highest privilege role."""
        # Role enum values are ordered by privilege
        role_order = [
            Role.DEVELOPER,
            Role.ADMIN,
            Role.STAFF,
            Role.OPERATOR,
            Role.USER,
            Role.GUEST,
        ]
        for role in role_order:
            if role in self.roles:
                return role
        return Role.GUEST

    def has_role(self, role: Role) -> bool:
        """Check if user has a specific role."""
        return role in self.roles


# Anonymous/guest user singleton
ANONYMOUS_USER = User(
    username="anonymous",
    display_name="Guest",
    roles={Role.GUEST},
)


@dataclass
class Session:
    """Represents an active user session.

    Attributes:
        user: The authenticated user.
        token: Authentication token (if applicable).
        refresh_token: Token for refreshing authentication.
        created_at: Session creation time.
        last_activity: Last user activity time.
        metadata: Additional session data.
    """

    user: User
    token: str | None = None
    refresh_token: str | None = None
    id_token: str | None = None
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    last_activity: datetime = field(default_factory=lambda: datetime.now(UTC))
    metadata: dict[str, Any] = field(default_factory=dict)

    def update_activity(self) -> None:
        """Update the last activity timestamp."""
        self.last_activity = datetime.now(UTC)

    @property
    def is_valid(self) -> bool:
        """Check if the session is still valid."""
        return not self.user.is_expired


class SessionManager(QObject):
    """
    Manages user sessions and authentication state.

    SessionManager coordinates:
    - Authentication flow with providers
    - Session lifecycle (create, refresh, destroy)
    - Offline mode handling
    - Permission checking via PolicyEngine

    Signals:
        state_changed: Emitted when auth state changes (new_state, old_state).
        user_changed: Emitted when user changes (new_user).
        offline_mode_changed: Emitted when offline mode changes (is_offline).

    Example:
        >>> manager = SessionManager()
        >>> manager.set_provider(LocalAuthProvider())
        >>> await manager.login("user", "pass")
        >>> manager.check_permission(Permission.DEVICE_CONTROL)
        True
    """

    state_changed = Signal(AuthState, AuthState)  # new, old
    user_changed = Signal(User)
    offline_mode_changed = Signal(bool)
    # Service-key expiry (auth-v2 keys are minted once, at login, with no renewal).
    # Each fires once per minted key: (service, expires_at).
    service_key_expiring = Signal(str, object)
    service_key_expired = Signal(str, object)

    _instance: SessionManager | None = None
    _lock = threading.RLock()

    def __init__(self, parent: QObject | None = None) -> None:
        """Initialize the session manager."""
        super().__init__(parent)
        self._state = AuthState.UNAUTHENTICATED
        self._session: Session | None = None
        self._provider: AuthProvider | None = None
        self._policy_engine = PolicyEngine()
        self._offline_mode = False

        # Service-key cache (auth-v2): per-(user, service) API keys minted at
        # login. See docs/superpowers/specs/2026-05-17-lightfall-auth-v2-design.md.
        self._service_keys: dict[str, MintedKey] = {}
        self._keys_lock = threading.RLock()

        # Base URL each key was minted against, for shutdown-time revocation.
        self._service_key_urls: dict[str, str] = {}

        # Services whose key has been handed out via get_minted_key() for
        # embedding in a dispatch payload (e.g. NATS pipeline jobs). A leased
        # key may be in use by a detached executor that outlives this app
        # session, so revoke_unleased_service_keys() must not touch it — the
        # full TTL is the contract that lets long-running experiments finish.
        self._leased_services: set[str] = set()

        # Auth-v2: id_token survives mint for RP-initiated logout. Set by
        # _mint_all_service_keys; consumed by logout(); cleared on logout
        # completion or on reset().
        self._id_token_for_logout: str | None = None

        # (service, first_eight, stage) already announced; stage is "expiring"/"expired".
        self._expiry_announced: set[tuple[str, str, str]] = set()
        # Polls key expiry. Created and started here (GUI thread): attach_session runs
        # on a worker thread, where a QTimer can't be started.
        self._expiry_timer = QTimer(self)
        self._expiry_timer.setInterval(self.EXPIRY_CHECK_INTERVAL_MS)
        self._expiry_timer.timeout.connect(self.check_service_key_expiry)
        self._expiry_timer.start()

        # Reconnection timer for offline mode
        self._reconnect_timer = QTimer(self)
        self._reconnect_timer.timeout.connect(self._attempt_reconnect)

    @classmethod
    def get_instance(cls) -> SessionManager:
        """Get the singleton SessionManager instance."""
        if cls._instance is None:
            with cls._lock:
                if cls._instance is None:
                    cls._instance = cls()
        return cls._instance

    @classmethod
    def reset(cls) -> None:
        """Reset the singleton instance (for testing)."""
        with cls._lock:
            if cls._instance is not None:
                cls._instance._id_token_for_logout = None
                cls._instance._reconnect_timer.stop()
                cls._instance.deleteLater()
            cls._instance = None

    @property
    def state(self) -> AuthState:
        """Current authentication state."""
        return self._state

    @property
    def session(self) -> Session | None:
        """Current session, if any."""
        return self._session

    @property
    def provider(self) -> AuthProvider | None:
        """The auth provider set by ``set_provider`` (read-only; None until one is set)."""
        return self._provider

    @property
    def current_user(self) -> User:
        """Current user (anonymous if not authenticated)."""
        if self._session and self._session.is_valid:
            return self._session.user
        return ANONYMOUS_USER

    @property
    def is_authenticated(self) -> bool:
        """Check if a user is currently authenticated."""
        return self._state == AuthState.AUTHENTICATED and self._session is not None

    @property
    def is_offline(self) -> bool:
        """Check if in offline mode."""
        return self._offline_mode

    @property
    def policy_engine(self) -> PolicyEngine:
        """Access the policy engine for permission checks."""
        return self._policy_engine

    def get_api_key(self, service: str) -> str | None:
        """Return the cached API-key secret for a service, or None if absent or expired.

        Consumers (e.g. ServiceKeyAuth) call this on every request so that a
        re-login that refreshes the cache is picked up immediately.
        """
        with self._keys_lock:
            minted = self._service_keys.get(service)
            if minted is None or minted.is_expired:
                return None
            return minted.secret

    def get_minted_key(self, service: str) -> MintedKey | None:
        """Return the full cached record (for NATS payload embedding), or None if absent or expired.

        Filters expired keys the same way get_api_key does — NATS dispatchers
        that embed an expired key would just hand the executor a dead
        credential. Callers that genuinely need to inspect expired keys can
        read the cache directly.
        """
        with self._keys_lock:
            minted = self._service_keys.get(service)
            if minted is not None and minted.is_expired:
                return None
            if minted is not None:
                self._leased_services.add(service)
            return minted

    EXPIRY_WARNING = timedelta(minutes=15)
    EXPIRY_CHECK_INTERVAL_MS = 60_000

    def check_service_key_expiry(self, now: datetime | None = None) -> None:
        """Announce keys that expire within EXPIRY_WARNING, or have expired.

        Emits service_key_expiring / service_key_expired at most once per minted key
        (a re-login mints new keys, with new first_eight, which are announced afresh).
        """
        now = now or datetime.now(UTC)
        with self._keys_lock:
            keys = list(self._service_keys.items())
        for service, minted in keys:
            if minted.expires_at is None:
                continue
            if now >= minted.expires_at:
                self._announce_expiry(service, minted, "expired")
            elif minted.expires_at - now <= self.EXPIRY_WARNING:
                self._announce_expiry(service, minted, "expiring")

    def note_unauthorized(self, service: str) -> None:
        """A request to ``service`` got 401. If its session key has expired, say so.

        Turns the server's bare "Requires scopes [...]. Request had scopes []" into a
        clear "session key expired, sign in again" (log + service_key_expired).
        """
        with self._keys_lock:
            minted = self._service_keys.get(service)
        if minted is not None and minted.is_expired:
            self._announce_expiry(service, minted, "expired")

    def _announce_expiry(self, service: str, minted: MintedKey, stage: str) -> None:
        mark = (service, minted.first_eight, stage)
        with self._keys_lock:
            if mark in self._expiry_announced:
                return
            self._expiry_announced.add(mark)
        when = minted.expires_at.isoformat() if minted.expires_at else "?"
        if stage == "expired":
            logger.warning(
                "session key for {} (first_eight={}) expired at {}: requests to it are "
                "now unauthenticated (401). Sign in to Lightfall again.",
                service, minted.first_eight, when,
            )
            self.service_key_expired.emit(service, minted.expires_at)
        else:
            logger.warning(
                "session key for {} (first_eight={}) expires at {}. Sign in again before "
                "then to keep access.", service, minted.first_eight, when,
            )
            self.service_key_expiring.emit(service, minted.expires_at)

    # Default scopes per service. See spec §"Scopes".
    #
    # Tiled validates requested scopes against `principal.roles[*].scopes`
    # (DB-stored Tiled roles), NOT against the user's OIDC scopes. A fresh
    # Keycloak user typically has no Tiled roles assigned, so any explicit
    # scope request (including `openid`) is rejected with 403:
    #
    #     Requested scopes [...] must be a subset of the principal's
    #     scopes [].
    #
    # `inherit` is a Tiled metascope that always passes validation and is
    # resolved to the principal's current effective scopes at request time
    # (see tiled.server.authentication line 360-365). That is exactly the
    # semantics we want for a session apikey: whatever the user is allowed
    # to do today via the ALS access policy, the apikey can do.
    _SERVICE_SCOPES: dict[str, list[str]] = {
        "tiled": ["inherit"],
        "logbook": [],  # logbook has no granular scope model
    }

    @staticmethod
    def _csm_scopes() -> list[str]:
        from lightfall.devices.backend_types.csm import CSM_KEY_SCOPES

        return list(CSM_KEY_SCOPES)

    _SESSION_KEY_LIFETIME = 604800  # 7 days, per spec

    @classmethod
    def _session_key_lifetime(cls, identity: str | None = None) -> int:
        """Return the mint TTL in seconds from preferences.

        Defaults to the spec's 7 days. A shorter value (set in the Tiled
        settings page) is meant for development, where sessions are restarted
        constantly and week-long keys pile up against the server's
        per-principal cap. Headless contexts without a preferences subsystem
        fall back to the default.

        The mint runs at login, before scoped preferences activate (and it must:
        the scope fetch authenticates with the logbook key minted here). So the
        value is resolved through ``identity``'s scope chain from last session's
        cache, not the plain pre-scope read, which would return a stale local
        value that the Preferences page no longer shows (see
        PreferencesManager.get_for_user).
        """
        key = "tiled_session_key_lifetime"
        try:
            from lightfall.ui.preferences.manager import PreferencesManager

            prefs = PreferencesManager.get_instance()
            get_for_user = getattr(prefs, "get_for_user", None)
            if get_for_user is None:  # older/fake managers
                raw, source = prefs.get(key, cls._SESSION_KEY_LIFETIME), "local"
            else:
                raw, source = get_for_user(key, identity, cls._SESSION_KEY_LIFETIME)
                if source != "local":
                    cls._log_local_disagreement(prefs, key, raw, source)
            lifetime = int(raw)
            if lifetime > 0:
                logger.info("session key lifetime {}s (from {})", lifetime, source)
                return lifetime
        except Exception as e:
            logger.debug("session key lifetime unavailable ({}); using default", e)
        return cls._SESSION_KEY_LIFETIME

    @staticmethod
    def _log_local_disagreement(prefs: Any, key: str, value: Any, source: str) -> None:
        """Warn when this machine's local value differs from the scoped one used.

        The local value is left alone: it is what this console falls back to offline,
        and deleting a user's file value silently is worse than a log line.
        """
        try:
            local = prefs._pre_scope_get(key, None)
        except Exception:
            return
        if local is not None and local != value:
            logger.warning(
                "{}: local config has {!r} but the scoped value is {!r} ({}); using the "
                "scoped value. The local value only applies when scopes are unavailable.",
                key, local, value, source,
            )

    def _mint_all_service_keys(self, bearer_token: str) -> None:
        """Mint a session key per configured service in sequence.

        Called by login() once authentication succeeds. Failures are logged,
        never raised — login degrades but does not fail per spec.

        Mints session keys for Tiled and Logbook. Each service mint is
        independent: a failure on one service is logged and skipped, leaving
        the other service's cached key intact.

        Synchronous httpx + small N, so serial execution keeps the code
        simple. If N grows beyond a handful of services or any mint ever
        blocks for noticeable wall time, switch to a thread pool here.
        """
        from lightfall.logbook.url import get_logbook_base_url

        # CSM first: one key per distinct CSM base URL among device-backend rows.
        # Its key is what asks CSM which Tiled server this console uses, so the
        # Tiled key below is minted against that server (tiled_discovery).
        csm_urls: dict[str, str] = {}
        csm_bases: list[str] = []
        try:
            from lightfall.devices.backend_types.csm import csm_mint_targets, csm_service_id

            for base in csm_mint_targets():
                csm_bases.append(base)
                csm_urls[csm_service_id(base)] = base + "/api/v1"
        except Exception as e:  # prefs unavailable (headless) -> no CSM keys
            logger.debug("CSM mint targets unavailable: {}", e)

        hostname = self._hostname_for_note()
        sub = (
            self._session.user.attributes.get("sub", "unknown")
            if self._session and self._session.user
            else "unknown"
        )
        note = f"lightfall {hostname} {sub}"

        username = (
            self._session.user.username if self._session and self._session.user else None
        )
        lifetime = self._session_key_lifetime(username)
        self._mint_keys(csm_urls, bearer_token, lifetime, note)
        tiled_base = self._discover_tiled_base(csm_bases)
        self._mint_keys(
            {
                "tiled": tiled_base.rstrip("/") + "/api/v1",
                "logbook": get_logbook_base_url().rstrip("/") + "/api/v1",
            },
            bearer_token,
            lifetime,
            note,
        )

        # Bearer + refresh + id_token are no longer used by any consumer
        # (auth-v2). Preserve id_token for KeycloakAuthProvider.logout, then
        # discard the rest. Storing on the manager (not Session) makes the
        # invariant explicit: Session.token is None means "logged in via
        # auth-v2".
        if self._session is not None:
            self._id_token_for_logout = self._session.id_token
            self._session.token = None
            self._session.refresh_token = None
            self._session.id_token = None

    def _discover_tiled_base(self, csm_bases: list[str]) -> str:
        """The Tiled server root to mint against: CSM's answer, or the configured one.

        Asks the first CSM whose key was just minted which Tiled server serves
        this console's ``site.bind`` (lightfall.services.tiled_discovery), and
        remembers the answer for the session when it should win over the
        ``tiled_url`` preference. Never raises.

        Args:
            csm_bases: The CSM base URLs minted this login, facility CSM first.

        Returns:
            The Tiled server root (no ``/api/v1``).
        """
        from lightfall.services import tiled_discovery
        from lightfall.services.tiled_service import get_tiled_base_url

        tiled_discovery.set_active_url(None)
        configured = get_tiled_base_url()
        try:
            from lightfall.devices.backend_types.csm import csm_service_id
            from lightfall.scopes.site import get_site_bind
            from lightfall.services.tiled_service import _load_tiled_url_pref

            bind = get_site_bind()
            if bind == "facility" or not csm_bases:
                return configured
            base = csm_bases[0]
            key = self.get_api_key(csm_service_id(base))
            if not key:
                logger.info("Tiled discovery skipped: no CSM key for {}", base)
                return configured
            found = tiled_discovery.discover(base, key, bind)
            try:
                explicit = _load_tiled_url_pref() or None
            except Exception:
                explicit = None
            chosen = tiled_discovery.choose_url(explicit, found)
            if chosen:
                tiled_discovery.set_active_url(chosen)
                logger.info("Tiled: CSM names {} for {} ({})", chosen, bind, found.scope)
                return chosen
            if found is not None:
                logger.info(
                    "Tiled: CSM's facility-wide {} does not override the configured {}",
                    found.url,
                    explicit,
                )
        except Exception as e:  # discovery must never fail a login
            logger.warning("Tiled discovery failed; using the configured URL: {}", e)
        return configured

    def _mint_keys(self, urls: dict[str, str], bearer_token: str, lifetime, note: str) -> None:
        """Mint and cache one session key per service, logging failures.

        Args:
            urls: Service id -> its API root.
            bearer_token: The Keycloak bearer from this login.
            lifetime: Key lifetime in seconds.
            note: The note recorded with each key.
        """
        for service, url in urls.items():
            scopes = self._SERVICE_SCOPES.get(service)
            if scopes is None:
                scopes = self._csm_scopes() if service.startswith("csm:") else []
            try:
                minted = mint_service_key(
                    url,
                    bearer_token,
                    expires_in=lifetime,
                    scopes=scopes,
                    note=note,
                )
            except Exception as e:
                # Promoted from warning to error: a failed mint means every
                # subsequent request to this service goes out unauthenticated,
                # which surfaces as a confusing 401 far from the actual cause.
                # The actual server response body is logged at ERROR by
                # `mint_service_key` itself, so the warning here adds context
                # rather than swallowing the failure.
                logger.error(
                    "mint failed for service={} url={}: {}", service, url, e
                )
                continue

            with self._keys_lock:
                self._service_keys[service] = minted
                self._service_key_urls[service] = url
                self._leased_services.discard(service)
            logger.info("session key cached for service={}", service)

    def revoke_unleased_service_keys(self) -> None:
        """Revoke this session's keys that no detached consumer holds.

        Called on logout and clean app exit so that restart-heavy use (e.g.
        development) doesn't accumulate live week-long keys against the
        server's per-principal cap. Keys handed out via get_minted_key()
        (embedded in pipeline-job payloads for executors that may outlive
        this process) are skipped — they keep their full TTL.

        Each key revokes itself: the Keycloak bearer is long gone by now,
        and a principal may always delete its own keys. Best-effort
        throughout; the TTL is the backstop.
        """
        with self._keys_lock:
            to_revoke = {
                service: (minted, self._service_key_urls.get(service))
                for service, minted in self._service_keys.items()
                if service not in self._leased_services and not minted.is_expired
            }
        for service, (minted, url) in to_revoke.items():
            if not url:
                continue
            # Short timeout: app-exit calls this inside a 5s shutdown-watchdog
            # budget, and a hung service must not eat the rest of teardown.
            revoke_service_key(
                url,
                first_eight=minted.first_eight,
                api_key=minted.secret,
                timeout=2.0,
            )
            with self._keys_lock:
                self._service_keys.pop(service, None)
                self._service_key_urls.pop(service, None)
            logger.info("session key revoked on exit for service={}", service)

    @staticmethod
    def _hostname_for_note() -> str:
        """Return the local hostname for mint audit notes; falls back gracefully."""
        import socket
        try:
            return socket.gethostname()
        except Exception:
            return "unknown-host"

    def _set_state(self, new_state: AuthState) -> None:
        """Update authentication state and emit signal."""
        if new_state != self._state:
            old_state = self._state
            self._state = new_state
            logger.info("Auth state: {} -> {}", old_state.name, new_state.name)
            self.state_changed.emit(new_state, old_state)

    def set_provider(self, provider: AuthProvider) -> None:
        """Set the authentication provider.

        Args:
            provider: The authentication provider to use.
        """
        self._provider = provider
        logger.info("Auth provider set: {}", provider.__class__.__name__)

    def attach_session(self, session: Session) -> None:
        """Attach an already-authenticated Session.

        Used by both ``login()`` and ``LoginDialog``. Owns the full
        post-authentication sequence: cache the Session, mint per-service
        API keys (auth-v2, see _mint_all_service_keys), transition to
        AUTHENTICATED, and emit user_changed.

        The mint round runs synchronously — this method is meant to be
        called from a background thread (LoginDialog runs login in a
        QThreadFuture; ``login()`` wraps the call in ``asyncio.to_thread``).
        Calling from the GUI thread will briefly block on the mint POSTs.

        Failure of any individual service mint is logged and swallowed.
        Logging in degrades but does not fail per the auth-v2 spec.
        """
        self._session = session
        if session.token:
            self._mint_all_service_keys(session.token)
        self._set_state(AuthState.AUTHENTICATED)
        self.user_changed.emit(session.user)

    async def login(
        self,
        username: str | None = None,
        password: str | None = None,
        **kwargs: Any,
    ) -> bool:
        """Authenticate a user.

        Args:
            username: Username for password auth.
            password: Password for password auth.
            **kwargs: Additional auth parameters for the provider.

        Returns:
            True if authentication succeeded.
        """
        if self._provider is None:
            logger.error("No authentication provider configured")
            self._set_state(AuthState.ERROR)
            return False

        self._set_state(AuthState.AUTHENTICATING)

        try:
            session = await self._provider.authenticate(
                username=username,
                password=password,
                **kwargs,
            )

            if session:
                # Run attach_session in a worker so the synchronous mint
                # POSTs do not block this coroutine's event loop.
                import asyncio
                await asyncio.to_thread(self.attach_session, session)
                logger.info("User '{}' authenticated", session.user.username)

                # Exit offline mode if we were in it
                if self._offline_mode:
                    self._set_offline_mode(False)

                return True
            else:
                self._set_state(AuthState.UNAUTHENTICATED)
                return False

        except Exception as e:
            logger.error("Authentication failed: {}", e)
            self._set_state(AuthState.ERROR)
            return False

    async def logout(self) -> None:
        """End the current session."""
        if self._session is None:
            return

        # Revoke service keys first: the provider step talks to Keycloak and
        # the embedded browser, and a hard failure there must not leak keys.
        self.revoke_unleased_service_keys()

        if self._provider:
            # Restore id_token (stashed at mint time) so RP-initiated logout
            # works after the post-mint clearing. Clear the slot in finally so
            # a provider exception doesn't leak it.
            if self._id_token_for_logout:
                self._session.id_token = self._id_token_for_logout
            try:
                await self._provider.logout(self._session)
            except Exception as e:
                logger.warning("Logout cleanup failed: {}", e)
            finally:
                self._id_token_for_logout = None

        old_user = self._session.user
        self._session = None
        with self._keys_lock:
            self._service_keys.clear()
            self._service_key_urls.clear()
            self._leased_services.clear()
        from lightfall.services.tiled_discovery import set_active_url

        set_active_url(None)  # the next login asks CSM again
        self._set_state(AuthState.UNAUTHENTICATED)
        self.user_changed.emit(ANONYMOUS_USER)
        logger.info("User '{}' logged out", old_user.username)

        # Purge synced logbook data so the local DB stays lean
        try:
            from lightfall.logbook.client import LogbookClient
            client = LogbookClient.get_instance()
            if client._initialized:
                client.purge_synced()
        except Exception as exc:
            logger.debug("Logbook purge on logout skipped: {}", exc)

    async def refresh_session(self) -> bool:
        """Attempt to refresh the current session.

        Returns:
            True if refresh succeeded.
        """
        if self._session is None or self._provider is None:
            return False

        try:
            new_session = await self._provider.refresh(self._session)
            if new_session:
                self._session = new_session
                logger.debug("Session refreshed for '{}'", new_session.user.username)
                return True
        except Exception as e:
            logger.warning("Session refresh failed: {}", e)

        return False

    def enter_offline_mode(self) -> None:
        """Enter offline mode due to network unavailability."""
        if self._offline_mode:
            return

        self._set_offline_mode(True)
        self._set_state(AuthState.OFFLINE)

        # Start reconnection attempts
        self._reconnect_timer.start(30000)  # Try every 30 seconds

    def _set_offline_mode(self, offline: bool) -> None:
        """Set offline mode state."""
        if offline != self._offline_mode:
            self._offline_mode = offline
            self.offline_mode_changed.emit(offline)
            logger.info("Offline mode: {}", "enabled" if offline else "disabled")

            if not offline:
                self._reconnect_timer.stop()

    def _attempt_reconnect(self) -> None:
        """Attempt to reconnect to authentication service.

        PySide6 QTimer cannot await async slots, so we run the async
        reconnection logic via QThreadFuture with its own event loop.
        """
        if self._provider is None:
            return

        import asyncio

        from lightfall.utils.threads import QThreadFuture

        async def _reconnect():
            if await self._provider.check_connectivity():
                return True
            return False

        def _run():
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            try:
                return loop.run_until_complete(_reconnect())
            finally:
                loop.close()

        def _on_done(connected):
            if not connected:
                return
            logger.info("Authentication service reconnected")
            self._set_offline_mode(False)
            # Auth-v2: there is no in-session re-mint. Reconnection just clears
            # offline mode and restores the prior auth state. The user must
            # re-login if their service keys have expired in the meantime.
            if self._session is not None:
                self._set_state(AuthState.AUTHENTICATED)
            else:
                self._set_state(AuthState.UNAUTHENTICATED)

        def _on_error(exc):
            pass  # Still offline

        QThreadFuture(
            _run,
            callback_slot=_on_done,
            except_slot=_on_error,
            key="session-reconnect",
            name="session-reconnect",
        ).start()

    # Permission checking shortcuts

    def check_permission(
        self,
        permission: Permission,
        context: dict[str, Any] | None = None,
    ) -> bool:
        """Check if current user has a permission.

        In offline mode, only view permissions are allowed.

        Args:
            permission: The permission to check.
            context: Optional ABAC context.

        Returns:
            True if permission is granted.
        """
        if self._offline_mode:
            # In offline mode, only allow view permissions
            view_permissions = {
                Permission.DEVICE_VIEW,
                Permission.SCAN_VIEW,
                Permission.DATA_VIEW,
                Permission.CONFIG_VIEW,
                Permission.PANEL_VIEW_BASIC,
                Permission.LOGBOOK_VIEW,
            }
            if permission not in view_permissions:
                return False

        return self._policy_engine.check_permission(
            self.current_user,
            permission,
            context,
        )

    def require_permission(
        self,
        permission: Permission,
        context: dict[str, Any] | None = None,
    ) -> None:
        """Require a permission, raising if not granted.

        Args:
            permission: The permission required.
            context: Optional ABAC context.

        Raises:
            PermissionError: If permission is not granted.
        """
        # Same offline rule as check_permission(): view permissions stay
        # available, everything else is refused.
        if self._offline_mode and not self.check_permission(permission, context):
            raise PermissionError("Operation not permitted in offline mode")

        self._policy_engine.require_permission(
            self.current_user,
            permission,
            context,
        )

    def get_user_permissions(self) -> set[Permission]:
        """Get all permissions for the current user."""
        if self._offline_mode:
            # Return only view permissions in offline mode
            return {
                Permission.DEVICE_VIEW,
                Permission.SCAN_VIEW,
                Permission.DATA_VIEW,
                Permission.CONFIG_VIEW,
                Permission.PANEL_VIEW_BASIC,
                Permission.LOGBOOK_VIEW,
            }
        return self._policy_engine.get_user_permissions(self.current_user)

    def update_activity(self) -> None:
        """Update session activity timestamp."""
        if self._session:
            self._session.update_activity()
