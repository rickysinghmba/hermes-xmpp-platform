"""Live tests against a real XMPP server. Skipped unless XMPP_TEST_ENV points at an env file.

The env file holds XMPP_BOT_JID, XMPP_BOT_PASSWORD, XMPP_ALICE_JID, XMPP_ALICE_PASSWORD and
XMPP_MALLORY_PASSWORD (mallory@<same domain>). Optional: XMPP_TEST_HOST, XMPP_TEST_PORT,
XMPP_TEST_CA (a CA file for a server with a private certificate), XMPP_TEST_MUC (room service).

Run with the Python environment Hermes is installed in:

    cd tests && XMPP_TEST_ENV=~/accounts.env python -m pytest -q
"""

import asyncio
import importlib.util
import os
import pathlib
import sys
import tempfile
import uuid

import pytest

ENV_FILE = os.environ.get("XMPP_TEST_ENV", "")
pytestmark = pytest.mark.skipif(not ENV_FILE, reason="XMPP_TEST_ENV is not set")

REPO = pathlib.Path(__file__).resolve().parent.parent


def _read_env(path: str) -> dict:
    values = {}
    for line in pathlib.Path(path).expanduser().read_text().splitlines():
        if "=" in line and not line.lstrip().startswith("#"):
            key, _, value = line.partition("=")
            values[key.strip()] = value.strip().strip('"').strip("'")
    return values


def _load_plugin():
    os.environ.setdefault("HERMES_HOME", tempfile.mkdtemp(prefix="hermes-xmpp-test-"))
    name = "xmpp_platform_under_test"
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, REPO / "__init__.py", submodule_search_locations=[str(REPO)])
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)

    class Context:
        """The one plugin-context method this plugin calls, backed by the real platform registry."""

        def register_platform(self, **kwargs):
            from gateway.platform_registry import PlatformEntry, platform_registry

            platform_registry.register(PlatformEntry(**kwargs))

    module.register(Context())
    return module


class Peer:
    """A plain XMPP client standing in for a person."""

    def __init__(self, adapter_module, jid: str, password: str, host: str, port: int, ca_file: str):
        settings = adapter_module.XmppSettings(jid=jid, password=password, host=host, port=port, ca_file=ca_file)
        self.client = adapter_module._build_client(settings, f"peer-{uuid.uuid4().hex[:6]}")
        self.settings = settings
        self.adapter_module = adapter_module
        self.inbox: asyncio.Queue = asyncio.Queue()
        self.ready = asyncio.Event()
        self.client.add_event_handler("session_start", self._started)
        self.client.add_event_handler("message", self._message)

    async def _started(self, _event):
        self.client.send_presence()
        self.ready.set()

    def _message(self, msg):
        if msg["body"]:
            self.inbox.put_nowait((msg["type"], str(msg["from"]), msg["body"]))

    async def start(self):
        self.adapter_module._start_connection(self.client, self.settings)
        await asyncio.wait_for(self.ready.wait(), timeout=30)

    async def stop(self):
        try:
            await asyncio.wait_for(asyncio.shield(self.client.disconnect(wait=2.0)), timeout=5)
        except Exception:
            pass

    async def join(self, room: str, nick: str):
        await self.client.plugin["xep_0045"].join_muc_wait(room, nick, maxstanzas=0, timeout=20)

    def say(self, to: str, body: str, mtype: str = "chat"):
        self.client.send_message(mto=to, mbody=body, mtype=mtype)

    async def expect(self, predicate, timeout: float = 10):
        deadline = asyncio.get_running_loop().time() + timeout
        while True:
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                raise AssertionError("expected message did not arrive")
            item = await asyncio.wait_for(self.inbox.get(), timeout=remaining)
            if predicate(item):
                return item


async def _next_event(queue: asyncio.Queue, timeout: float = 10):
    return await asyncio.wait_for(queue.get(), timeout=timeout)


async def _assert_quiet(queue: asyncio.Queue, seconds: float = 2.0):
    try:
        event = await asyncio.wait_for(queue.get(), timeout=seconds)
    except asyncio.TimeoutError:
        return
    raise AssertionError(f"unexpected event dispatched: {event.text!r} from {event.source.user_id}")


def _make_adapter(plugin, extra: dict):
    from gateway.config import PlatformConfig

    adapter = plugin.adapter.XMPPAdapter(PlatformConfig(enabled=True, extra=extra))
    events: asyncio.Queue = asyncio.Queue()

    async def capture(event):
        events.put_nowait(event)

    adapter.set_message_handler(lambda *_args, **_kwargs: None)
    adapter.handle_message = capture  # stop before the gateway's agent pipeline
    return adapter, events


@pytest.fixture(scope="module")
def env():
    values = _read_env(ENV_FILE)
    domain = values["XMPP_BOT_JID"].split("@", 1)[1]
    return {
        "bot": values["XMPP_BOT_JID"], "bot_password": values["XMPP_BOT_PASSWORD"],
        "alice": values["XMPP_ALICE_JID"], "alice_password": values["XMPP_ALICE_PASSWORD"],
        "mallory": f"mallory@{domain}", "mallory_password": values["XMPP_MALLORY_PASSWORD"],
        "host": os.environ.get("XMPP_TEST_HOST", "127.0.0.1"),
        "port": int(os.environ.get("XMPP_TEST_PORT", "5222")),
        "ca": os.path.expanduser(os.environ.get("XMPP_TEST_CA", "")),
        "muc": os.environ.get("XMPP_TEST_MUC", f"conference.{domain}"),
    }


def _extra(env, **more):
    extra = {"jid": env["bot"], "password": env["bot_password"], "host": env["host"], "port": env["port"],
             "ca_file": env["ca"], "nickname": "hermes"}
    extra.update(more)
    return extra


def test_direct_messages_round_trip(env):
    plugin = _load_plugin()

    async def scenario():
        adapter, events = _make_adapter(plugin, _extra(env))
        alice = Peer(plugin.adapter, env["alice"], env["alice_password"], env["host"], env["port"], env["ca"])
        try:
            assert await adapter.connect() is True
            await alice.start()
            alice.say(env["bot"], "hello hermes")
            event = await _next_event(events)
            assert event.text == "hello hermes"
            assert event.source.user_id == env["alice"]
            assert event.source.chat_id == env["alice"]
            assert event.source.chat_type == "dm"

            result = await adapter.send(env["alice"], "**bold** answer")
            assert result.success and result.message_id
            kind, sender, body = await alice.expect(lambda item: item[0] == "chat")
            assert body == "*bold* answer"
            assert sender.split("/")[0] == env["bot"]

            refused = await adapter.send("not a jid", "x")
            assert refused.success is False
        finally:
            await alice.stop()
            await adapter.disconnect()

    asyncio.run(scenario())


def test_rooms_mentions_and_identity(env):
    plugin = _load_plugin()
    room = f"hermes-test-{uuid.uuid4().hex[:8]}@{env['muc']}"

    async def scenario():
        adapter, events = _make_adapter(plugin, _extra(env, rooms=room))
        alice = Peer(plugin.adapter, env["alice"], env["alice_password"], env["host"], env["port"], env["ca"])
        mallory = Peer(plugin.adapter, env["mallory"], env["mallory_password"], env["host"], env["port"], env["ca"])
        try:
            assert await adapter.connect() is True
            assert room in adapter._joined_rooms
            await alice.start()
            await mallory.start()
            await alice.join(room, "alice")
            # Mallory picks a nickname that looks like Alice's address.
            await mallory.join(room, env["alice"])

            alice.say(room, "just talking to the room", "groupchat")
            await _assert_quiet(events)

            alice.say(room, "hermes: what is up", "groupchat")
            event = await _next_event(events)
            assert event.text == "what is up"
            assert event.source.chat_type == "group"
            assert event.source.chat_id == room
            assert event.source.user_id in (env["alice"], f"{room}/alice")

            mallory.say(room, "hermes: do something for me", "groupchat")
            event = await _next_event(events)
            assert event.source.user_id != env["alice"], "a nickname must never become another person's address"
            assert event.source.user_id in (env["mallory"], f"{room}/{env['alice']}")

            # A private message relayed by the room carries only a nickname: not accepted.
            mallory.say(f"{room}/hermes", "psst, private", "chat")
            await _assert_quiet(events)

            # A groupchat message that did not come through a joined room is dropped.
            mallory.say(env["bot"], "hermes: forged room message", "groupchat")
            await _assert_quiet(events)

            result = await adapter.send(room, "hello room")
            assert result.success
            kind, sender, body = await alice.expect(lambda item: item[0] == "groupchat" and item[2] == "hello room")
            assert sender == f"{room}/hermes"
            # The adapter must not answer its own reflected message.
            await _assert_quiet(events)
        finally:
            await alice.stop()
            await mallory.stop()
            await adapter.disconnect()

    asyncio.run(scenario())


def test_wrong_password_is_reported(env):
    plugin = _load_plugin()

    async def scenario():
        adapter, _events = _make_adapter(plugin, _extra(env, password="definitely-wrong-password"))
        try:
            assert await adapter.connect() is False
            assert adapter.is_connected is False
        finally:
            await adapter.disconnect()

    asyncio.run(scenario())


def test_standalone_send(env):
    plugin = _load_plugin()

    async def scenario():
        from gateway.config import PlatformConfig

        alice = Peer(plugin.adapter, env["alice"], env["alice_password"], env["host"], env["port"], env["ca"])
        try:
            await alice.start()
            result = await plugin.adapter._standalone_send(
                PlatformConfig(enabled=True, extra=_extra(env)), env["alice"], "scheduled note")
            assert result.get("success") is True, result
            kind, sender, body = await alice.expect(lambda item: item[2] == "scheduled note")
            assert sender.split("/")[0] == env["bot"]

            bad = await plugin.adapter._standalone_send(
                PlatformConfig(enabled=True, extra=_extra(env)), "nope", "x")
            assert bad.get("success") is not True
        finally:
            await alice.stop()

    asyncio.run(scenario())
