import re

import pytest

from app.core.settings import settings
from app.services import api_keys, youtube
from app.services.dependencies import _issue_and_store_tokens

from .conftest import WATCH


@pytest.fixture
def sign_in(client, db):
    async def go(user) -> dict[str, str]:
        access, _ = await _issue_and_store_tokens(db, user.id, user.email)
        client.cookies.set("access_token", access)
        page = await client.get("/")
        token = re.search(r'name="csrf-token" content="([^"]+)"', page.text)[1]
        return {"X-CSRF-Token": token, "HX-Request": "true"}

    return go


@pytest.mark.parametrize("path", ["/", "/api-docs", "/terms-of-service", "/privacy-policy"])
async def test_public_pages(client, path):
    reply = await client.get(path, headers={"Accept": "text/html"})
    assert reply.status_code == 200
    assert "trial" not in reply.text.lower()


async def test_landing_page_shows_the_plans(client):
    text = (await client.get("/")).text
    for expected in ("$10", "$29", "$79", "3,000 credits", "10,000 credits", "30,000 credits"):
        assert expected in text


async def test_dashboard_key_and_try_flow(client, db, yt, make_user, sign_in):
    user = await make_user()
    headers = await sign_in(user)
    assert "You have no keys yet" in (await client.get("/")).text

    created = await client.post("/api-keys", data={"name": "<b>Prod</b>"}, headers=headers)
    key = re.search(r"yts_[\w-]{43}", created.text)[0]
    assert "&lt;b&gt;Prod" in created.text and "<b>Prod" not in created.text
    assert key not in (await client.get("/")).text
    bearer = {"Authorization": f"Bearer {key}"}
    assert (await client.get("/v1/usage", headers=bearer)).status_code == 200

    tried = await client.post("/try", data={"url": WATCH, "language": "en"}, headers=headers)
    assert "Hello there" in tried.text and "99 credits left" in tried.text
    failed = await client.post("/try", data={"url": "https://x.com"}, headers=headers)
    assert "not a YouTube video URL" in failed.text

    key_id = (await api_keys.list_keys(db, user.id))[0].id
    gone = await client.post(f"/api-keys/{key_id}/revoke", headers=headers)
    assert gone.status_code == 303
    assert (await client.get("/v1/usage", headers=bearer)).status_code == 401


async def test_dashboard_actions_need_a_session_and_csrf_token(client, yt, make_user, sign_in):
    for path in ("/api-keys", "/try"):
        assert (await client.post(path)).status_code == 302
    await sign_in(await make_user())
    for path in ("/api-keys", "/try"):
        assert (await client.post(path, data={"url": WATCH})).status_code == 403
    assert yt.calls == []


async def test_a_login_cookie_does_not_open_the_api(client, make_user, sign_in):
    await sign_in(await make_user())
    assert (await client.get("/v1/usage")).status_code == 401


def buttons(html, kind):
    return set(re.findall(rf'data-{kind}-plan="(\w+)"', html))


async def test_account_page_offers_the_right_changes(client, monkeypatch, make_user, sign_in):
    await sign_in(await make_user())
    html = (await client.get("/account")).text
    assert len(buttons(html, "buy")) == 6 and not buttons(html, "change")

    await sign_in(await make_user("pri_pro_monthly"))
    html = (await client.get("/account")).text
    assert not buttons(html, "buy")
    assert buttons(html, "change") == {
        "starter_monthly", "pro_yearly", "scale_monthly", "scale_yearly",
    }  # fmt: skip
    assert "Current plan · monthly" in html


async def test_production_needs_a_proxy(monkeypatch):
    values = settings.model_dump() | {
        "ENV": "production",
        "BASE_URL": "https://example.com",
        "GOOGLE_CLIENT_ID": "id",
        "GOOGLE_CLIENT_SECRET": "secret",
    }
    with pytest.raises(ValueError, match="PROXY_URL"):
        type(settings)(**values)
    assert youtube._MeteredSession().proxies == {}
