"""Network reply syntax and resolution without interpreting resource roles."""

import httpx
import pytest

from hmcpctl.client._network_uri import reference

BASE = httpx.URL("https://example.test/rest/owner/collection?q")


@pytest.mark.parametrize(
    "raw",
    [
        ":bad",
        "1foo:bar",
        "ht%70:host",
        "http:x",
        "https:/path",
        "https:///path",
        "///path",
        "https://user@host",
        "//@host",
        "//host:0",
        "//host:65536",
        "//:42",
        "//invalid%",
        pytest.param("//host:" + "1" * 5000, id="long-port"),
        "//[::1]tail",
        "//before[::1]",
        "//[v1.]",
        "//[::1%25zone]",
        "//[bad]",
        "//[1.2.3.4]",
        "a:b#one#two",
        "?q=[",
        "a/./b\\x/..",
        " \nhelp",
        "x\t/..",
        "café",
        "bad%0/..",
        "/bad|/..",
        "/bad]/..",
        "?bad%/",
        "#bad%FG",
    ],
)
def test_invalid(raw):
    with pytest.raises(ValueError, match="Invalid|Missing"):
        reference(raw, BASE)


@pytest.mark.parametrize(
    ("raw", "path", "inherited"),
    [
        ("./1foo:bar/../z", "/rest/owner/z", 2),
        ("../owner/z", "/rest/owner/z", 1),
        ("../..//x", "//x", 0),
        ("../../../../x", "/x", 0),
        ("a//../c", "/rest/owner/a/c", 2),
        ("a//b//", "/rest/owner/a//b//", 2),
        ("/rest//z/.", "/rest//z/", 0),
        ("../", "/rest/", 1),
        ("..", "/rest/", 1),
        (".", "/rest/owner/", 2),
        ("a/%2E%2e/%2F", "/rest/owner/a/%2E%2e/%2F", 2),
        ("//[::1]:443", "", 0),
        ("//[Vf.thing:1]/path", "/path", 0),
        ("https://host:/", "/", 0),
        ("example://host:65536/help", "/help", 0),
        ("urn:uuid:abc", "uuid:abc", 0),
        ("foo:a/../b", "/b", 0),
        ("file:///a/../b", "/b", 0),
    ],
)
def test_resolution(raw, path, inherited):
    result = reference(raw, BASE)
    assert result.raw == raw
    assert result.resolved.path == path
    assert result.inherited == inherited


def test_empty_reference():
    result = reference("", BASE)
    assert result.raw == result.supplied.path == ""
    assert result.resolved == (
        "https",
        "example.test",
        "/rest/owner/collection",
        "q",
        None,
    )
    assert result.inherited == 3


def test_components():
    raw = "HtTpS://ExAmple.test:1234/a//../%41/?x:y/?#here?/"
    result = reference(raw, BASE)
    assert result.supplied == (
        "HtTpS",
        "ExAmple.test:1234",
        "/a//../%41/",
        "x:y/?",
        "here?/",
    )
    assert result.resolved == (
        "HtTpS",
        "ExAmple.test:1234",
        "/a/%41/",
        "x:y/?",
        "here?/",
    )
    assert reference("#", BASE).resolved == (
        "https",
        "example.test",
        "/rest/owner/collection",
        "q",
        "",
    )
    assert reference("?", BASE).resolved.query == ""
    assert reference("?next", BASE).inherited == 3
    assert reference("//host", BASE).resolved.authority == "host"
