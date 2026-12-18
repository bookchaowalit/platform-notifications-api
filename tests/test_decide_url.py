"""EMPIRE_DECIDE_URL: only decide goes to the decide URL (identity cutover canary)."""

import uuid

import httpx
import pytest

from solo_notifications.platform import Action, HttpPlatform


def recording_client(seen: list[str]) -> httpx.Client:
    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(f"{request.url.host}{request.url.path}")
        if request.url.path.endswith("/decide"):
            return httpx.Response(200, json={"decision": "allow", "reason": "allowed"})
        if request.url.path == "/v1/executions":
            return httpx.Response(
                201, json={"execution_id": str(uuid.uuid4()), "status": "running"}
            )
        return httpx.Response(200, json={"outcome": "ok"})

    return httpx.Client(transport=httpx.MockTransport(handler))


ACTION = Action("notifications.notification:read", "notification", "*")


def test_decide_goes_to_the_decide_url_and_writes_stay_on_the_platform():
    seen: list[str] = []
    platform = HttpPlatform(
        "https://platform.example",
        client=recording_client(seen),
        decide_url="https://identity.example/",
    )
    assert platform.decide("tok", "api", ACTION) is True
    execution, _, _ = platform.begin("tok", "api", ACTION, None, None)
    platform.finish("tok", "api", execution, {"status": "succeeded"})
    platform.publish("tok", {"type": "x"})
    assert seen == [
        "identity.example/v1/authz/decide",
        "platform.example/v1/executions",
        f"platform.example/v1/executions/{execution}/finish",
        "platform.example/v1/graph/events",
    ]


def test_without_a_decide_url_everything_stays_on_the_platform():
    seen: list[str] = []
    platform = HttpPlatform("https://platform.example", client=recording_client(seen))
    platform.decide("tok", "api", ACTION)
    assert seen == ["platform.example/v1/authz/decide"]


def test_an_insecure_decide_url_is_refused_by_name():
    with pytest.raises(ValueError, match="EMPIRE_DECIDE_URL must be https"):
        HttpPlatform("https://platform.example", decide_url="http://identity.example")


@pytest.mark.parametrize(
    "url",
    [
        "https:///v1",
        "https://identity.example/?x=1",
        "https://identity.example/#frag",
        "https://identity.example?",
        "https://identity.example#",
        "https://user:pw@identity.example",
    ],
)
def test_a_decide_url_that_is_not_a_plain_base_is_refused(url):
    with pytest.raises(ValueError, match="EMPIRE_DECIDE_URL must be"):
        HttpPlatform("https://platform.example", decide_url=url)
