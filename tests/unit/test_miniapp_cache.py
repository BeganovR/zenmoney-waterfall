from unittest.mock import AsyncMock, call
from urllib.parse import parse_qs, urlsplit

from aiogram.types import MenuButtonCommands, MenuButtonDefault, MenuButtonWebApp, WebAppInfo
from httpx import ASGITransport, AsyncClient

from app.bot import refresh_mini_app_menu
from app.interfaces.api.main import create_app
from app.telegram_config import versioned_mini_app_url


async def test_entry_points_never_cache_but_fingerprinted_assets_do(tmp_path):
    index = '<script src="/assets/index-Abcd_123.js"></script>'
    (tmp_path / "index.html").write_text(index)
    (tmp_path / "manifest.webmanifest").write_text("{}")
    (tmp_path / "favicon.svg").write_text("<svg/>")
    (tmp_path / "assets").mkdir()
    (tmp_path / "assets/index-Abcd_123.js").write_text("export {}")
    transport = ASGITransport(app=create_app(static_dir=tmp_path))
    async with AsyncClient(transport=transport, base_url="http://localhost") as client:
        for path in ("/", "/index.html", "/calendar/expenses", "/manifest.webmanifest"):
            for method in ("GET", "HEAD"):
                response = await client.request(method, path, headers={"If-None-Match": "*"})
                assert response.status_code == 200
                assert response.headers["cache-control"] == (
                    "no-store, no-cache, must-revalidate, max-age=0"
                )
                assert response.headers["pragma"] == "no-cache"
                assert response.headers["expires"] == "0"
                assert "etag" not in response.headers
                assert "last-modified" not in response.headers
        assert (await client.get("/calendar/expenses")).text == index
        assert (await client.get("/assets/index-Abcd_123.js")).headers["cache-control"] == (
            "public, max-age=31536000, immutable"
        )
        assert "cache-control" not in (await client.get("/favicon.svg")).headers
        for path in ("/api/unknown", "/assets/unknown", "/missing.js"):
            assert (await client.get(path)).status_code == 404


def test_launch_url_changes_with_the_entry_html(tmp_path):
    url = "https://example.test/?v=old&view=plan#budget"
    assert versioned_mini_app_url("", tmp_path) == ""
    assert versioned_mini_app_url(url, tmp_path) == url
    index = tmp_path / "index.html"
    index.write_text("old bundle")
    first = versioned_mini_app_url(url, tmp_path)
    parts = urlsplit(first)
    assert parts.fragment == "budget"
    query = parse_qs(parts.query)
    assert query["view"] == ["plan"]
    assert len(query["v"]) == 1 and len(query["v"][0]) == 12
    index.write_text("new bundle")
    assert versioned_mini_app_url(url, tmp_path) != first


async def test_menu_refresh_keeps_label_and_custom_buttons(tmp_path, monkeypatch):
    (tmp_path / "index.html").write_text("new bundle")
    monkeypatch.setenv("FRONTEND_DIST", str(tmp_path))
    bot = AsyncMock()
    original = "https://example.test/?view=plan"
    bot.get_chat_menu_button.side_effect = [
        MenuButtonWebApp(text="Водопад", web_app=WebAppInfo(url=original)),
        MenuButtonDefault(),
        MenuButtonCommands(),
        MenuButtonWebApp(text="Другое", web_app=WebAppInfo(url="https://custom.test/")),
    ]
    await refresh_mini_app_menu(bot, "https://example.test", frozenset({1, 2, 3}))
    expected = MenuButtonWebApp(
        text="Водопад", web_app=WebAppInfo(url=versioned_mini_app_url(original))
    )
    assert bot.set_chat_menu_button.await_args_list == [
        call(chat_id=None, menu_button=expected),
        call(chat_id=1, menu_button=expected),
    ]
