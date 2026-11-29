import importlib.util
import pathlib
import sys

_spec = importlib.util.spec_from_file_location("xmpp_core", pathlib.Path(__file__).parent.parent / "xmpp_core.py")
core = importlib.util.module_from_spec(_spec)
sys.modules["xmpp_core"] = core
_spec.loader.exec_module(core)


def test_bare_jid_and_resource():
    assert core.bare_jid("Alice@Example.org/Phone") == "alice@example.org"
    assert core.bare_jid("") == ""
    assert core.resource_of("room@conf.example.org/Nick Name") == "Nick Name"
    assert core.resource_of("alice@example.org") == ""


def test_valid_bare_jid():
    assert core.is_valid_bare_jid("alice@example.org")
    for bad in ("", "alice", "@example.org", "alice@", "a@b/c", "a b@example.org", "a@b@c",
                "alice@example.org\n<x/>", "a'@b", 'a"@b', "a<b@c", "a&b@c"):
        assert not core.is_valid_bare_jid(bad), bad


def test_strip_mention_at_start():
    assert core.strip_mention("hermes: what time is it", "hermes") == "what time is it"
    assert core.strip_mention("Hermes, hello", "hermes") == "hello"
    assert core.strip_mention("@hermes hello", "hermes") == "hello"
    assert core.strip_mention("hermes", "hermes") == ""


def test_strip_mention_inline_and_none():
    assert core.strip_mention("can you help @hermes please", "hermes") == "can you help  please"
    assert core.strip_mention("hermesbot: hi", "hermes") is None
    assert core.strip_mention("the hermes project is nice", "hermes") is None
    assert core.strip_mention("mail me at x@hermes.example", "hermes") is None
    assert core.strip_mention("hello", "") is None


def test_strip_mention_escapes_nick():
    assert core.strip_mention("a.b: hi", "a.b") == "hi"
    assert core.strip_mention("axb: hi", "a.b") is None


def test_message_styling():
    assert core.to_message_styling("**bold** and __also__") == "*bold* and *also*"
    assert core.to_message_styling("[site](https://example.org)") == "site (https://example.org)"
    assert core.to_message_styling("![alt](https://example.org/a.png)") == "https://example.org/a.png"
    assert core.to_message_styling("# Title\ntext") == "*Title*\ntext"


def test_message_styling_leaves_code_alone():
    text = "use `**kwargs` or\n```\n**not bold**\n```"
    assert core.to_message_styling(text) == text


def test_chunk_text():
    assert core.chunk_text("", 10) == []
    assert core.chunk_text("short", 10) == ["short"]
    chunks = core.chunk_text("one two three four five six seven", 12)
    assert all(len(chunk) <= 12 for chunk in chunks)
    assert " ".join(chunks) == "one two three four five six seven"
    assert core.chunk_text("a" * 25, 10) == ["a" * 10, "a" * 10, "a" * 5]


def test_clean_text_removes_illegal_xml_characters():
    assert core.clean_text("ok\x00\x01\x1f\ttab\nline") == "ok\ttab\nline"


def test_as_bool_and_split_csv():
    assert core.as_bool("false", True) is False
    assert core.as_bool("YES", False) is True
    assert core.as_bool("maybe", True) is True
    assert core.as_bool(None, False) is False
    assert core.split_csv(" a@b , ,c@d ") == ["a@b", "c@d"]
    assert core.split_csv(["x", " y "]) == ["x", "y"]
    assert core.split_csv(None) == []
