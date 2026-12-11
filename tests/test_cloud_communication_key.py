"""The communication key comes from listCommunicate when communicate has none (issue #3)."""
import asyncio

from conftest import INTEGRATION, load

cloud = load(INTEGRATION / "cloud.py")

MAC = "B0E9FE000002"
KEY = {"key": "00112233445566778899aabbccddeeff", "keyId": "5a", "keyType": "user"}


def _client(answers):
    settings = {"group_id": "G1", "urc_device_id": "b0:e9:fe:00:00:02", "access_token": "a"}

    async def save(access, refresh):
        pass

    client = cloud.SwitchBotCloudClient(None, settings, save)
    calls = []

    async def post(path, body, renew=True):
        calls.append((path, body))
        answer = answers[path]
        if isinstance(answer, Exception):
            raise answer
        return answer

    client.post = post
    return client, calls


def _credentials(client):
    return cloud.parse_communication_credentials(asyncio.run(client.get_communication_key()))


def test_the_single_request_is_enough_when_it_has_the_key():
    client, calls = _client({"/wonder/keys/v1/communicate": {"communicationKey": KEY}})
    assert _credentials(client) == (bytes.fromhex(KEY["key"]), 0x5A)
    assert calls == [("/wonder/keys/v1/communicate",
                      {"groupID": "G1", "keyType": "user", "device_mac": MAC})]


def test_an_empty_answer_falls_back_to_the_batch_request_of_app_10_5():
    client, calls = _client({
        "/wonder/keys/v1/communicate": {},
        "/wonder/keys/v1/listCommunicate": {"keyList": [
            {"deviceID": "B0E9FE000001", "communicateKey": KEY | {"keyId": "11"}},
            {"deviceID": MAC, "communicateKey": KEY},
        ]},
    })
    assert _credentials(client) == (bytes.fromhex(KEY["key"]), 0x5A)
    assert calls[1] == ("/wonder/keys/v1/listCommunicate", {"devices": [MAC]})


def test_a_refused_single_request_still_tries_the_batch_one():
    client, _calls = _client({
        "/wonder/keys/v1/communicate": cloud.CloudError("status 190"),
        "/wonder/keys/v1/listCommunicate": {"keyList": [{"deviceID": MAC, "communicateKey": KEY}]},
    })
    assert _credentials(client) == (bytes.fromhex(KEY["key"]), 0x5A)


def test_another_remotes_key_is_never_taken(caplog):
    client, _calls = _client({
        "/wonder/keys/v1/communicate": {"communicationKey": {}},
        "/wonder/keys/v1/listCommunicate": {"keyList": [
            {"deviceID": "B0E9FE000001", "communicateKey": KEY}]},
    })
    assert _credentials(client) is None
    assert "no communication key for B0E9FE000002" in caplog.text
    assert KEY["key"] not in caplog.text          # shapes are logged, never key values


def test_shape_description_has_no_values():
    assert cloud.describe_shape({"keyList": [1, 2], "communicationKey": {"key": "secret"}}) == (
        "{communicationKey:{key}, keyList:list[2]}")
