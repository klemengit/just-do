import httpx
import pytest

from justdo.api import Api, ApiError, Unauthorized


def make(server, token=None):
    return Api("http://srv/", token, transport=httpx.MockTransport(server.handler))


async def test_login_stores_token_and_sends_bearer(server):
    api = make(server)
    user = await api.login("ana", server.password)
    assert user["is_admin"] and api.token == "tok-good"
    await api.me()
    assert server.calls[-1] == ("GET", "/api/me", "tok-good")


async def test_wrong_password_is_unauthorized(server):
    with pytest.raises(Unauthorized):
        await make(server).login("ana", "nope")


async def test_public_address_202_is_explained(server):
    api = Api("http://srv", transport=httpx.MockTransport(lambda r: httpx.Response(202, json={"pending_id": "x"})))
    with pytest.raises(ApiError) as e:
        await api.login("a", "b")
    assert e.value.status == 202 and "tailnet" in e.value.message


async def test_revoked_token_raises_unauthorized(server):
    with pytest.raises(Unauthorized):
        await make(server, "old").me()


async def test_network_error_is_api_error_status_0(server):
    server.fail_network = True
    with pytest.raises(ApiError) as e:
        await make(server, "tok-good").me()
    assert e.value.status == 0


async def test_non_admin_gets_403_and_uses_own_devices():
    from conftest import FakeServer
    s = FakeServer(admin=False)
    api = make(s, "tok-good")
    with pytest.raises(ApiError) as e:
        await api.pending()
    assert e.value.status == 403
    devs = await api.devices(admin=False)
    assert [d["username"] for d in devs] == ["ana"]
    assert s.calls[-1][1] == "/api/me/devices"


async def test_calls_use_the_right_paths(server):
    api = make(server, "tok-good")
    await api.approve("aaaa11112222")
    await api.revoke_device("d2d2d2d2d2d2", admin=True)
    assert [c[:2] for c in server.calls] == [
        ("POST", "/api/admin/pending/aaaa11112222/approve"),
        ("DELETE", "/api/admin/devices/d2d2d2d2d2d2"),
    ]
