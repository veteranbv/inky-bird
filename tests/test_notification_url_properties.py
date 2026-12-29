import pytest
from hypothesis import example, given
from hypothesis import strategies as st

from inky_bird_frame.config import validate_notification_url
from inky_bird_frame.errors import ConfigurationError


@given(
    scheme=st.sampled_from(
        [
            "json",
            "jsons",
            "xml",
            "xmls",
            "form",
            "forms",
            "http",
            "https",
            "ntfy",
            "ntfys",
            "gotify",
            "gotifys",
            "hassios",
            "file",
            "macosx",
        ]
    ),
    host=st.sampled_from(
        [
            "hooks.example.test",
            "localhost.",
            "127.0.0.1",
            "[::1]",
            "169.254.169.254",
            "[fe80::1]",
            "0.0.0.0",
            "[::]",
            "224.0.0.1",
            "[ff02::1]",
        ]
    ),
    query=st.sampled_from(
        ["", "?verify=yes", "?verify=no", "?verify=0", "?VERIFY=off", "?verify=false", "?ca_file=x"]
    ),
)
@example(scheme="jsons", host="hooks.example.test", query="?verify=yes")
@example(scheme="jsons", host="hooks.example.test", query="?x=y;%76erify=NO")
@example(scheme="ntfys", host="[::ffff:127.0.0.1]", query="")
@example(scheme="syslog", host="hooks.example.test", query="")
def test_notification_url_policy(scheme: str, host: str, query: str) -> None:
    url = f"{scheme}://{host}/topic{query}"
    if (
        scheme not in {"syslog", "macosx", "file"}
        and host == "hooks.example.test"
        and query in {"", "?verify=yes"}
    ):
        assert validate_notification_url(url) == scheme
    else:
        with pytest.raises(ConfigurationError):
            validate_notification_url(url)
