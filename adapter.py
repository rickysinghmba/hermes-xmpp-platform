"""XMPP (Jabber) platform adapter for Hermes Agent.

Connects one XMPP account to the Hermes gateway. People message the account
directly, or mention it in multi-user chat rooms (XEP-0045) it has joined.

Settings come from the profile's env (``XMPP_*``) or from
``gateway.platforms.xmpp.extra`` in config.yaml; env wins. See README.md.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import datetime
import logging
import uuid
from pathlib import Path
from typing import Any, Optional

from gateway.config import Platform
from gateway.platforms._shared import extra_or_secret, get_scoped_secret, seed_extra_from_env, send_error
from gateway.platforms.base import BasePlatformAdapter, SendResult
from gateway.platforms.event import MessageEvent, MessageType
from gateway.platforms.helpers import MessageDeduplicator

from .xmpp_core import (
    as_bool,
    bare_jid,
    chunk_text,
    clean_text,
    is_valid_bare_jid,
    resource_of,
    split_csv,
    strip_mention,
    to_message_styling,
)

logger = logging.getLogger(__name__)

PLATFORM = "xmpp"
DEFAULT_NICK = "hermes"
DEFAULT_PORT = 5222
MAX_MESSAGE_LENGTH = 4000
CONNECT_TIMEOUT = 30.0
JOIN_TIMEOUT = 20.0

NS_DELAY = "urn:xmpp:delay"
NS_STANZA_ID = "urn:xmpp:sid:0"
NS_MUC_USER = "http://jabber.org/protocol/muc#user"
NS_CHATSTATES = "http://jabber.org/protocol/chatstates"


def _slixmpp():
    """Import slixmpp on first use so a missing dependency is a clear message, not an import crash."""
    import slixmpp

    return slixmpp


def _has_slixmpp() -> bool:
    try:
        _slixmpp()
    except Exception:
        return False
    return True


@dataclasses.dataclass
class XmppSettings:
    """Everything the adapter needs, resolved once from env and config.yaml."""

    jid: str = ""
    password: str = ""
    host: str = ""
    port: int = DEFAULT_PORT
    nickname: str = DEFAULT_NICK
    rooms: tuple = ()
    require_mention: bool = True
    ca_file: str = ""
    direct_tls: bool = False

    @property
    def configured(self) -> bool:
        return bool(is_valid_bare_jid(self.jid) and self.password)


def load_settings(config) -> XmppSettings:
    extra = getattr(config, "extra", None) or {}

    def read(key: str, env: str, default: Any = "") -> Any:
        return extra_or_secret(extra, key, env, default)

    try:
        port = int(read("port", "XMPP_PORT", DEFAULT_PORT) or DEFAULT_PORT)
    except (TypeError, ValueError):
        port = DEFAULT_PORT
    rooms = tuple(dict.fromkeys(bare_jid(room) for room in split_csv(read("rooms", "XMPP_ROOMS")) if is_valid_bare_jid(bare_jid(room))))
    return XmppSettings(
        jid=bare_jid(str(read("jid", "XMPP_JID") or "")),
        password=str(read("password", "XMPP_PASSWORD") or ""),
        host=str(read("host", "XMPP_HOST") or "").strip(),
        port=port,
        nickname=str(read("nickname", "XMPP_NICKNAME", DEFAULT_NICK) or DEFAULT_NICK).strip() or DEFAULT_NICK,
        rooms=rooms,
        require_mention=as_bool(read("require_mention", "XMPP_REQUIRE_MENTION", True), True),
        ca_file=str(read("ca_file", "XMPP_CA_FILE") or "").strip(),
        direct_tls=as_bool(read("direct_tls", "XMPP_DIRECT_TLS", False), False),
    )


def _build_client(settings: XmppSettings, resource: str):
    """Create a slixmpp client. TLS with certificate and hostname checks is slixmpp's default and is kept."""
    slixmpp = _slixmpp()
    client = slixmpp.ClientXMPP(f"{settings.jid}/{resource}", settings.password)
    client.enable_plaintext = False  # never send credentials or messages without TLS
    if settings.ca_file:
        client.ca_certs = Path(settings.ca_file).expanduser()
    client.register_plugin("xep_0004")  # data forms
    client.register_plugin("xep_0030")  # service discovery
    client.register_plugin("xep_0045")  # multi-user chat
    client.register_plugin("xep_0085")  # chat state notifications
    client.register_plugin("xep_0199", {"keepalive": True, "interval": 120, "timeout": 30})  # ping
    client.register_plugin("xep_0203")  # delayed delivery
    return client


def _start_connection(client, settings: XmppSettings) -> None:
    if settings.host:
        # An explicit host and port speak one kind of TLS: STARTTLS (the usual 5222) or,
        # with XMPP_DIRECT_TLS, TLS from the first byte (the usual 5223).
        client.enable_direct_tls = settings.direct_tls
        client.enable_starttls = not settings.direct_tls
        client.connect(settings.host, settings.port)
    else:
        client.connect()  # SRV lookup on the JID's domain


async def _close_client(client, wait: float = 2.0) -> None:
    """Sign out and stop every background task the client started."""
    with contextlib.suppress(Exception):
        await asyncio.wait_for(asyncio.shield(client.disconnect(wait=wait)), timeout=wait + 3.0)
    with contextlib.suppress(Exception):
        client.cancel_connection_attempt()
    task = getattr(client, "_run_out_filters", None)  # slixmpp's send loop; left running after a failed sign-in
    if task is not None and not task.done():
        task.cancel()


async def _join_room(client, room: str, nick: str) -> None:
    """Join a room and wait for the server's answer. Raises if the room refuses.

    When the server reports that the join created a new room (status 201), accept the
    default settings; servers keep a new room locked until its creator does.
    """
    muc = client.plugin["xep_0045"]
    result = await muc.join_muc_wait(room, nick, maxstanzas=0, timeout=JOIN_TIMEOUT)
    presence = result[0] if isinstance(result, tuple) else getattr(result, "presence", None)
    codes: set = set()
    with contextlib.suppress(Exception):
        codes = set(presence["muc"]["status_codes"])
    if 201 in codes:
        with contextlib.suppress(Exception):
            form = client.plugin["xep_0004"].make_form(ftype="submit")
            await muc.set_room_config(room, form, timeout=JOIN_TIMEOUT)


def _stanza_message_id(msg, trusted_by: str) -> str:
    """A stable id for de-duplication.

    A ``stanza-id`` is only trusted when it was stamped by ``trusted_by`` (the room for room
    messages, our own account for direct ones); anyone can put a stanza-id from another
    ``by`` in a message they send.
    """
    for element in msg.xml.findall(f"{{{NS_STANZA_ID}}}stanza-id"):
        if bare_jid(element.get("by", "")) == trusted_by and element.get("id"):
            return f"sid:{trusted_by}:{element.get('id')}"
    client_id = msg.get("id") or ""
    if client_id:
        return f"cid:{str(msg['from'])}:{client_id}"
    return uuid.uuid4().hex


class XMPPAdapter(BasePlatformAdapter):
    """Hermes gateway adapter for one XMPP account."""

    def __init__(self, config, **kwargs):
        super().__init__(config=config, platform=Platform(PLATFORM))
        self.settings = load_settings(config)
        self._client = None
        self._dedup = MessageDeduplicator(ttl_seconds=600)
        self._joined_rooms: dict[str, str] = {}  # room bare JID -> our nickname there
        self._session_ready: Optional[asyncio.Event] = None
        self._connect_error: Optional[tuple] = None
        self._closing = False
        self._lost_reported = False
        self._unreachable = False

    @property
    def name(self) -> str:
        return "XMPP"

    # ── connection ───────────────────────────────────────────────────────────

    def _fail(self, code: str, message: str, *, retryable: bool) -> bool:
        self._set_fatal_error(code, message, retryable=retryable)
        return False

    async def connect(self, *, is_reconnect: bool = False) -> bool:
        settings = self.settings
        if not settings.configured:
            logger.error("XMPP: XMPP_JID and XMPP_PASSWORD must be set")
            return self._fail("config_missing", "XMPP_JID and XMPP_PASSWORD must be set", retryable=False)
        if not _has_slixmpp():
            return self._fail("dependency_missing", "The slixmpp package is not installed", retryable=False)
        if settings.ca_file and not Path(settings.ca_file).expanduser().is_file():
            return self._fail("config_invalid", "XMPP_CA_FILE does not point to a file", retryable=False)
        if not self._acquire_platform_lock(PLATFORM, settings.jid, f"XMPP account {settings.jid}"):
            return False

        self._closing = False
        self._lost_reported = False
        self._connect_error = None
        self._unreachable = False
        self._session_ready = asyncio.Event()
        client = _build_client(settings, f"hermes-{uuid.uuid4().hex[:8]}")
        self._client = client
        client.add_event_handler("session_start", self._on_session_start)
        client.add_event_handler("failed_auth", self._on_failed_auth)
        client.add_event_handler("connection_failed", self._on_connection_failed)
        client.add_event_handler("ssl_invalid_chain", self._on_bad_certificate)
        client.add_event_handler("disconnected", self._on_disconnected)
        client.add_event_handler("message", self._on_message)

        try:
            _start_connection(client, settings)
            await asyncio.wait_for(self._session_ready.wait(), timeout=CONNECT_TIMEOUT)
        except asyncio.TimeoutError:
            await self._teardown()
            if self._unreachable:
                return self._fail("connect_failed", "Could not reach the XMPP server", retryable=True)
            return self._fail("connect_timeout", "The XMPP server did not complete sign-in in time", retryable=True)
        except Exception as exc:  # pragma: no cover - defensive
            await self._teardown()
            return self._fail("connect_failed", str(exc), retryable=True)

        if self._connect_error:
            code, message, retryable = self._connect_error
            await self._teardown()
            return self._fail(code, message, retryable=retryable)

        for room in settings.rooms:
            await self._enter_room(room)

        self._mark_connected()
        logger.info("XMPP: connected as %s, rooms joined: %d", settings.jid, len(self._joined_rooms))
        self._wire_plugin_handlers(client)
        return True

    async def disconnect(self) -> None:
        self._closing = True
        with contextlib.suppress(Exception):
            self._release_platform_lock()
        self._mark_disconnected()
        await self._teardown()

    async def _teardown(self) -> None:
        client, self._client = self._client, None
        self._joined_rooms.clear()
        if client is None:
            return
        self._closing = True
        await _close_client(client)

    async def _enter_room(self, room: str) -> None:
        client = self._client
        if client is None:
            return
        try:
            await _join_room(client, room, self.settings.nickname)
        except Exception as exc:
            logger.warning("XMPP: could not join room %s: %s", room, type(exc).__name__)
            return
        self._joined_rooms[room] = self.settings.nickname
        logger.info("XMPP: joined room %s", room)

    # ── slixmpp events ───────────────────────────────────────────────────────

    async def _on_session_start(self, _event) -> None:
        client = self._client
        if client is None:
            return
        try:
            client.send_presence()
            await client.get_roster()
        except Exception as exc:
            logger.debug("XMPP: roster fetch failed: %s", type(exc).__name__)
        if self._session_ready:
            self._session_ready.set()

    def _signal_connect_error(self, code: str, message: str, retryable: bool) -> None:
        if self._session_ready and not self._session_ready.is_set():
            self._connect_error = (code, message, retryable)
            self._session_ready.set()

    def _on_failed_auth(self, _event) -> None:
        self._signal_connect_error("auth_failed", "The XMPP server rejected the account or password", False)

    def _on_connection_failed(self, _event) -> None:
        # slixmpp reports each failed attempt and then tries the next address or method,
        # so this is remembered for the timeout message rather than treated as final.
        self._unreachable = True

    def _on_bad_certificate(self, event) -> None:
        logger.error("XMPP: TLS certificate check failed: %s", getattr(event, "verify_message", None) or type(event).__name__)
        self._signal_connect_error("tls_failed", "The XMPP server's TLS certificate could not be verified", False)
        client = self._client
        if client is not None:
            with contextlib.suppress(Exception):
                client.abort()

    async def _on_disconnected(self, _event) -> None:
        if self._closing or self._lost_reported:
            return
        if self._session_ready and not self._session_ready.is_set():
            self._signal_connect_error("connect_failed", "The XMPP server closed the connection", True)
            return
        self._lost_reported = True
        client = self._client
        if client is not None:
            with contextlib.suppress(Exception):
                client.cancel_connection_attempt()  # the Hermes gateway owns reconnection
        if self.is_connected:
            logger.warning("XMPP: connection lost")
            self._set_fatal_error("connection_lost", "XMPP connection closed unexpectedly", retryable=True)
            await self._notify_fatal_error()

    async def _on_message(self, msg) -> None:
        try:
            await self._handle_stanza(msg)
        except Exception as exc:
            logger.warning("XMPP: error handling a message: %s", type(exc).__name__)

    async def _handle_stanza(self, msg) -> None:
        if not self._message_handler:
            return
        msg_type = msg["type"]
        body = clean_text(msg["body"] or "").strip()
        if msg_type not in ("chat", "normal", "groupchat") or not body:
            return
        sender = str(msg["from"])
        sender_bare = bare_jid(sender)
        if msg_type == "groupchat":
            await self._handle_room_message(msg, sender, sender_bare, body)
            return
        # Direct message. A private message relayed by a room arrives from an occupant JID
        # (room@service/nick); its sender is only a nickname, so it is not accepted.
        if sender_bare in self._joined_rooms or sender_bare in self.settings.rooms:
            return
        if msg.xml.find(f"{{{NS_MUC_USER}}}x") is not None:
            return
        if sender_bare == self.settings.jid:
            return
        message_id = _stanza_message_id(msg, self.settings.jid)
        if self._dedup.is_duplicate(message_id):
            return
        await self._dispatch(body, chat_id=sender_bare, chat_type="dm", user_id=sender_bare,
                             user_name=sender_bare.split("@", 1)[0], message_id=message_id)

    async def _handle_room_message(self, msg, sender: str, room: str, body: str) -> None:
        our_nick = self._joined_rooms.get(room)
        if our_nick is None:
            return  # not a room this account joined
        nick = resource_of(sender)
        if not nick or nick == our_nick:
            return  # the room itself, or our own message reflected back
        if msg.xml.find(f"{{{NS_DELAY}}}delay") is not None:
            return  # room history replayed on join
        if self.settings.require_mention:
            stripped = strip_mention(body, our_nick)
            if stripped is None:
                return
            body = stripped or body
        message_id = _stanza_message_id(msg, room)
        if self._dedup.is_duplicate(message_id):
            return
        # The nickname is chosen by the sender. The room tells members each occupant's real
        # address only in non-anonymous rooms; when it does, that address is the user id.
        real = ""
        client = self._client
        if client is not None:
            with contextlib.suppress(Exception):
                real = bare_jid(str(client.plugin["xep_0045"].get_jid_property(room, nick, "jid") or ""))
        user_id = real if is_valid_bare_jid(real) else f"{room}/{nick}"
        await self._dispatch(body, chat_id=room, chat_type="group", user_id=user_id, user_name=nick,
                             message_id=message_id)

    async def _dispatch(self, text: str, *, chat_id: str, chat_type: str, user_id: str, user_name: str,
                        message_id: str) -> None:
        source = self.build_source(chat_id=chat_id, chat_name=chat_id, chat_type=chat_type,
                                   user_id=user_id, user_name=user_name, message_id=message_id)
        await self.handle_message(MessageEvent(text=text, message_type=MessageType.TEXT, source=source,
                                               message_id=message_id, timestamp=datetime.datetime.now()))

    # ── outbound ─────────────────────────────────────────────────────────────

    def _is_room(self, chat_id: str) -> bool:
        return chat_id in self._joined_rooms

    async def send(self, chat_id: str, content: str, reply_to: Optional[str] = None,
                   metadata: Optional[dict[str, Any]] = None) -> SendResult:
        client = self._client
        if client is None or not self.is_connected:
            return SendResult(success=False, error="Not connected", retryable=True)
        target = bare_jid(chat_id)
        if not is_valid_bare_jid(target):
            return SendResult(success=False, error="Not a valid XMPP address")
        mtype = "groupchat" if self._is_room(target) else "chat"
        chunks = chunk_text(clean_text(to_message_styling(content)), MAX_MESSAGE_LENGTH)
        if not chunks:
            return SendResult(success=False, error="Nothing to send")
        ids: list[str] = []
        try:
            for chunk in chunks:
                message = client.make_message(mto=target, mbody=chunk, mtype=mtype)
                message["id"] = client.new_id()
                message.send()
                ids.append(message["id"])
        except Exception as exc:
            return SendResult(success=False, error=type(exc).__name__, retryable=True)
        return SendResult(success=True, message_id=ids[-1], continuation_message_ids=tuple(ids[:-1]))

    async def send_typing(self, chat_id: str, metadata=None) -> None:
        """Send a "composing" chat state to a direct chat. Rooms are skipped: it would notify everyone."""
        client = self._client
        target = bare_jid(chat_id)
        if client is None or not self.is_connected or self._is_room(target) or not is_valid_bare_jid(target):
            return
        with contextlib.suppress(Exception):
            message = client.make_message(mto=target, mtype="chat")
            message["chat_state"] = "composing"
            message.send()

    async def get_chat_info(self, chat_id: str) -> dict[str, Any]:
        target = bare_jid(chat_id)
        return {"name": target, "type": "group" if self._is_room(target) else "dm", "chat_id": target}


# ── standalone send (cron running outside the gateway) ────────────────────────

async def _standalone_send(pconfig, chat_id: str, message: str, *, thread_id: Optional[str] = None,
                           media_files: Optional[list[str]] = None, force_document: bool = False) -> dict[str, Any]:
    """Sign in on a separate resource, send one message, and sign out."""
    settings = load_settings(pconfig)
    if not settings.configured:
        return send_error("XMPP standalone send: XMPP_JID and XMPP_PASSWORD must be configured", nothing_sent=True)
    if not _has_slixmpp():
        return send_error("XMPP standalone send: the slixmpp package is not installed", nothing_sent=True)
    target = bare_jid(chat_id or "")
    if not is_valid_bare_jid(target):
        return send_error("XMPP standalone send: not a valid XMPP address", nothing_sent=True)
    chunks = chunk_text(clean_text(to_message_styling(message)), MAX_MESSAGE_LENGTH)
    if not chunks:
        return send_error("XMPP standalone send: empty message", nothing_sent=True)

    ready = asyncio.Event()
    failure: list[str] = []
    client = _build_client(settings, f"hermes-cron-{uuid.uuid4().hex[:8]}")

    def _fail(reason: str):
        def handler(_event):
            if not ready.is_set():
                failure.append(reason)
                ready.set()
        return handler

    async def _started(_event):
        client.send_presence()
        ready.set()

    client.add_event_handler("session_start", _started)
    client.add_event_handler("failed_auth", _fail("the server rejected the account or password"))
    client.add_event_handler("ssl_invalid_chain", _fail("the server's TLS certificate could not be verified"))
    try:
        _start_connection(client, settings)
        await asyncio.wait_for(ready.wait(), timeout=CONNECT_TIMEOUT)
        if failure:
            return send_error(f"XMPP standalone send: {failure[0]}", nothing_sent=True)
        mtype = "chat"
        if target in settings.rooms:
            mtype = "groupchat"
            nick = f"{settings.nickname}-cron"
            try:
                await _join_room(client, target, nick)
            except Exception as exc:
                return send_error(f"XMPP standalone send: could not join the room ({type(exc).__name__})",
                                  nothing_sent=True)
        last_id = ""
        for chunk in chunks:
            stanza = client.make_message(mto=target, mbody=chunk, mtype=mtype)
            stanza["id"] = client.new_id()
            stanza.send()
            last_id = stanza["id"]
        return {"success": True, "message_id": last_id}
    except asyncio.TimeoutError:
        return send_error("XMPP standalone send: sign-in timed out", nothing_sent=True)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.debug("XMPP standalone send raised", exc_info=True)
        return send_error(f"XMPP standalone send failed: {type(exc).__name__}")
    finally:
        await _close_client(client, wait=3.0)


# ── plugin registration ───────────────────────────────────────────────────────

def check_requirements() -> bool:
    """Passive probe: is the account configured and the library present? Never installs anything."""
    return bool(get_scoped_secret("XMPP_JID", "") and get_scoped_secret("XMPP_PASSWORD", "") and _has_slixmpp())


def validate_config(config) -> bool:
    return load_settings(config).configured


def is_connected(config) -> bool:
    return validate_config(config)


def _env_enablement() -> Optional[dict]:
    """Seed ``PlatformConfig.extra`` from env so env-only setups show in ``hermes gateway status``."""
    jid = str(get_scoped_secret("XMPP_JID", "") or "").strip()
    if not jid or not str(get_scoped_secret("XMPP_PASSWORD", "") or "").strip():
        return None
    seed = seed_extra_from_env((
        ("XMPP_HOST", "host", None),
        ("XMPP_PORT", "port", int),
        ("XMPP_NICKNAME", "nickname", None),
        ("XMPP_ROOMS", "rooms", None),
        ("XMPP_REQUIRE_MENTION", "require_mention", lambda value: as_bool(value, True)),
        ("XMPP_CA_FILE", "ca_file", None),
        ("XMPP_DIRECT_TLS", "direct_tls", lambda value: as_bool(value, False)),
    ), home_env="XMPP_HOME_CHANNEL")
    return {"jid": jid, **seed}


def interactive_setup() -> None:
    """``hermes gateway setup`` flow."""
    from hermes_cli.cli_output import print_info, print_success, print_warning
    from hermes_cli.config import get_env_value, save_env_value
    from hermes_cli.setup import prompt, prompt_yes_no

    print_info("Connect Hermes to an XMPP (Jabber) account. Create a separate account for Hermes on your server.")
    jid = prompt("Hermes's XMPP address (e.g. hermes@example.org)", default=get_env_value("XMPP_JID") or "")
    if not jid or not is_valid_bare_jid(bare_jid(jid)):
        print_warning("A valid address like name@server is required. Skipping XMPP setup.")
        return
    save_env_value("XMPP_JID", bare_jid(jid))
    password = prompt("Password for that account", password=True)
    if password:
        save_env_value("XMPP_PASSWORD", password)
    elif not get_env_value("XMPP_PASSWORD"):
        print_warning("A password is required. Skipping XMPP setup.")
        return
    host = prompt("Server host, if it differs from the address's domain (leave empty to look it up)",
                  default=get_env_value("XMPP_HOST") or "")
    save_env_value("XMPP_HOST", host.strip())
    rooms = prompt("Rooms to join (comma-separated room addresses, leave empty for none)",
                   default=get_env_value("XMPP_ROOMS") or "")
    save_env_value("XMPP_ROOMS", ",".join(split_csv(rooms)))
    print_info("Access control: XMPP addresses are verified by the servers, so an allowlist of addresses is reliable.")
    if prompt_yes_no("Allow anyone who can message this account to use Hermes?", False):
        save_env_value("XMPP_ALLOW_ALL_USERS", "true")
        save_env_value("XMPP_ALLOWED_USERS", "")
        print_warning("Open access: anyone who knows the address can command Hermes.")
    else:
        save_env_value("XMPP_ALLOW_ALL_USERS", "false")
        allowed = prompt("Allowed addresses (comma-separated, e.g. you@example.org)",
                         default=get_env_value("XMPP_ALLOWED_USERS") or "")
        save_env_value("XMPP_ALLOWED_USERS", ",".join(bare_jid(item) for item in split_csv(allowed)))
    print_success("XMPP settings saved. Restart the gateway to apply them: hermes gateway restart")


def register(ctx) -> None:
    """Plugin entry point."""
    kwargs: dict[str, Any] = dict(
        name=PLATFORM,
        label="XMPP",
        dashboard_description="Chat with Hermes over XMPP (Jabber): direct messages and group chat rooms.",
        docs_url="https://github.com/rickysinghmba/hermes-xmpp-platform#readme",
        adapter_factory=XMPPAdapter,
        check_fn=check_requirements,
        validate_config=validate_config,
        is_connected=is_connected,
        required_env=["XMPP_JID", "XMPP_PASSWORD"],
        install_hint="Enable the plugin so Hermes installs its slixmpp dependency: hermes plugins enable xmpp-platform",
        setup_fn=interactive_setup,
        env_enablement_fn=_env_enablement,
        cron_deliver_env_var="XMPP_HOME_CHANNEL",
        standalone_sender_fn=_standalone_send,
        allowed_users_env="XMPP_ALLOWED_USERS",
        allow_all_env="XMPP_ALLOW_ALL_USERS",
        max_message_length=MAX_MESSAGE_LENGTH,
        emoji="💬",
        pii_safe=False,
        platform_hint=(
            "You are chatting over XMPP. Most XMPP clients show plain text with light styling: "
            "*bold*, _italic_, `code` and ``` code blocks. Tables, headings and images are not "
            "rendered, so write short paragraphs and simple lists. In group rooms people address "
            "you by your nickname."
        ),
    )
    try:
        from gateway.platform_registry import PlatformEntry

        known = {field.name for field in dataclasses.fields(PlatformEntry)}
    except Exception:
        known = set()
    for key, value in (("group_allowed_chats_env", "XMPP_GROUP_ALLOWED_CHATS"),
                       ("allowlist_suppresses_pairing", True)):
        if key in known:  # older Hermes versions reject unknown keyword arguments
            kwargs[key] = value
    ctx.register_platform(**kwargs)
