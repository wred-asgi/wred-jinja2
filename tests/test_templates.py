import asyncio
import inspect

import httpx
import pytest
from jinja2 import DictLoader, TemplateNotFound, UndefinedError
from wred import App, Request

from wred_jinja2 import TemplateBusy, Templates, TemplateTooLarge


async def test_route_renders_escaped_utf8_html_with_native_headers(tmp_path):
    (tmp_path / "page.html").write_text(
        '{% extends "base.html" %}{% block body %}{{ name }}:{{ request.path }}{% endblock %}'
    )
    (tmp_path / "base.html").write_text("<main>{% block body %}{% endblock %}</main>")
    templates = Templates(tmp_path)
    templates.preload("page.html", "base.html")
    app = App()

    @app.route("/hello/{name}")
    @templates.template("page.html")
    async def hello(request, name):
        return (
            {"name": name + '<script>"é"</script>'},
            [
                ("Set-Cookie", "a=1"),
                ("Set-Cookie", "b=2"),
                ("Content-Type", "application/json"),
                ("Content-Length", "1"),
            ],
            201,
        )

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app), base_url="http://test"
    ) as client:
        result = await client.get("/hello/Ada")
    assert result.status_code == 201
    assert (
        result.content
        == "<main>Ada&lt;script&gt;&#34;é&#34;&lt;/script&gt;:/hello/Ada</main>".encode()
    )
    assert result.headers["content-type"] == "text/html; charset=utf-8"
    assert result.headers.get_list("set-cookie") == ["a=1", "b=2"]
    assert "content-length" not in result.headers


async def test_async_context_is_isolated_between_concurrent_requests():
    templates = Templates(
        loader=DictLoader({"page": "{{ pause() }}{{ value }}:{{ request.path }}"})
    )

    async def pause():
        await asyncio.sleep(0)
        return ""

    templates.env.globals["pause"] = pause
    context = {"value": "<shared>"}

    async def render(number):
        request = Request({"path": f"/{number}", "method": "GET"}, None, None)
        return await templates.render("page", context, request=request)

    results = await asyncio.gather(*(render(n) for n in range(20)))
    assert [r[0].decode() for r in results] == [
        f"&lt;shared&gt;:/{n}" for n in range(20)
    ]
    assert context == {"value": "<shared>"}


@pytest.mark.parametrize(
    "kind", ["bytes", "str", "list", "asgi", "error", "redirect", "no_content", "reset"]
)
async def test_decorator_preserves_non_context_responses_and_metadata(kind):
    async def stream(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"stream"})

    result = {
        "bytes": b"raw",
        "str": "native",
        "list": [1],
        "asgi": stream,
        "error": ({"detail": "no"}, [], 403),
        "redirect": ({}, [("location", "/")], 302),
        "no_content": ({}, [], 204),
        "reset": ({}, [], 205),
    }[kind]
    templates = Templates(loader=DictLoader({}))  # Passthrough never loads a template.
    calls = []

    async def handler(request, first, *, item):
        """Original documentation."""
        calls.append((first, item))
        return result

    handler.__wred_openapi__ = {"security": [{"bearerAuth": []}], "custom": "kept"}
    wrapped = templates.template("missing.html")(handler)
    assert await wrapped(object(), "position", item="path") is result
    assert calls == [("position", "path")]
    assert inspect.signature(wrapped) == inspect.signature(handler)
    assert inspect.unwrap(wrapped) is handler
    assert wrapped.__wred_openapi__ == handler.__wred_openapi__
    assert wrapped.__doc__ == "Original documentation."


async def test_errors_are_not_retried_or_converted_to_html():
    templates = Templates(loader=DictLoader({"page": "{{ missing }}"}))
    calls = 0

    @templates.template("page")
    async def handler(request):
        nonlocal calls
        calls += 1
        return {}

    with pytest.raises(UndefinedError):
        await handler(object())
    assert calls == 1
    with pytest.raises(TemplateNotFound):
        await templates.render("absent")
    error = RuntimeError("application failure")

    @templates.template("page")
    async def failing(request):
        raise error

    with pytest.raises(RuntimeError) as caught:
        await failing(object())
    assert caught.value is error


async def test_output_limit_counts_utf8_bytes_and_releases_capacity():
    templates = Templates(
        loader=DictLoader({"page": "{% for value in values %}{{ value }}{% endfor %}"}),
        max_render_bytes=4,
        max_concurrent_renders=1,
    )
    assert (await templates.render("page", {"values": ["é", "é"]}))[0] == "éé".encode()
    with pytest.raises(TemplateTooLarge):
        await templates.render("page", {"values": ["é", "é", "é"]})
    assert (await templates.render("page", {"values": ["ok"]}))[0] == b"ok"


async def test_overload_cancellation_and_timeout_release_render_capacity():
    entered, closed = asyncio.Event(), asyncio.Event()
    templates = Templates(
        loader=DictLoader({"slow": "{{ stall() }}", "ok": "ok"}),
        max_concurrent_renders=1,
        timeout=0.05,
    )

    async def stall():
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            closed.set()

    templates.env.globals["stall"] = stall
    pending = asyncio.create_task(templates.render("slow"))
    try:
        await asyncio.wait_for(entered.wait(), 1)
        with pytest.raises(TemplateBusy):
            await templates.render("ok")
        pending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pending
        assert closed.is_set()
        assert (await templates.render("ok"))[0] == b"ok"
        with pytest.raises(TimeoutError):
            await templates.render("slow")
        assert (await templates.render("ok"))[0] == b"ok"
    finally:
        pending.cancel()
        await asyncio.gather(pending, return_exceptions=True)


async def test_direct_error_page_and_reserved_context():
    templates = Templates(loader=DictLoader({"error": "<h1>{{ message }}</h1>"}))
    assert await templates.render("error", {"message": "Not found"}, status=404) == (
        b"<h1>Not found</h1>",
        [("content-type", "text/html; charset=utf-8")],
        404,
    )
    with pytest.raises(ValueError, match="reserved"):
        await templates.render("error", {"request": "spoofed"})
    with pytest.raises(TypeError):
        await templates.render("error", ["invalid context"])
    for status in (True, 199, 204, 205, 304, 600):
        with pytest.raises(ValueError):
            await templates.render("error", {}, status=status)


@pytest.mark.parametrize(
    "option,value",
    [
        ("cache_size", -1),
        ("cache_size", 0),
        ("max_render_bytes", 0),
        ("max_concurrent_renders", True),
        ("timeout", 0),
        ("timeout", float("inf")),
        ("timeout", float("nan")),
        ("auto_reload", "yes"),
    ],
)
def test_invalid_resource_configuration_fails_at_startup(option, value):
    with pytest.raises((TypeError, ValueError)):
        Templates(loader=DictLoader({}), **{option: value})


async def test_filesystem_loader_blocks_parent_traversal(tmp_path):
    directory = tmp_path / "templates"
    directory.mkdir()
    (tmp_path / "private.txt").write_text("secret")
    templates = Templates(directory)
    with pytest.raises(TemplateNotFound):
        await templates.render("../private.txt")
