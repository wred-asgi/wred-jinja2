"""Async, autoescaped HTML templates using ordinary Wred response tuples."""

import asyncio
import math
from collections.abc import Mapping
from contextlib import aclosing
from functools import wraps

from jinja2 import BaseLoader, Environment, FileSystemLoader, StrictUndefined

__version__ = "0.1.0"
__all__ = ["TemplateBusy", "TemplateTooLarge", "Templates"]


class TemplateBusy(RuntimeError):
    """The per-worker concurrent rendering limit is exhausted."""


class TemplateTooLarge(ValueError):
    """The rendered UTF-8 body exceeds the configured byte limit."""


def _name(name):
    if not isinstance(name, str) or not name:
        raise ValueError("Template name must be a nonempty string")


def _positive_integer(value, name):
    if type(value) is not int or value < 1:
        raise ValueError(f"{name} must be a positive integer")


class Templates:
    """One Jinja environment per worker, configured before handling requests.

    Templates are trusted application code. Async filters/functions are awaited;
    Jinja loading, compilation, and synchronous template code remain synchronous.
    """

    def __init__(
        self,
        directory=None,
        *,
        loader=None,
        auto_reload=False,
        cache_size=400,
        max_render_bytes=1024 * 1024,
        max_concurrent_renders=32,
        timeout=5.0,
    ):
        if (directory is None) == (loader is None):
            raise ValueError("Supply exactly one of directory or loader")
        if loader is not None and not isinstance(loader, BaseLoader):
            raise TypeError("loader must be a Jinja BaseLoader")
        if type(auto_reload) is not bool:
            raise TypeError("auto_reload must be a bool")
        for name, value in (
            ("cache_size", cache_size),
            ("max_render_bytes", max_render_bytes),
            ("max_concurrent_renders", max_concurrent_renders),
        ):
            _positive_integer(value, name)
        if (
            isinstance(timeout, bool)
            or not isinstance(timeout, (int, float))
            or not math.isfinite(timeout)
            or timeout <= 0
        ):
            raise ValueError("timeout must be positive and finite")
        self.env = Environment(
            loader=loader if loader is not None else FileSystemLoader(directory),
            enable_async=True,
            autoescape=True,
            undefined=StrictUndefined,
            auto_reload=auto_reload,
            cache_size=cache_size,
        )
        self.max_render_bytes, self.timeout = max_render_bytes, timeout
        self._slots = asyncio.Semaphore(max_concurrent_renders)

    def preload(self, *names):
        """Load/compile named templates synchronously during worker startup.

        Include inherited/imported/included templates explicitly. Keep the warm
        set within cache_size; dynamically selected templates may still miss.
        """
        for name in names:
            _name(name)
            self.env.get_template(name)

    async def render(self, name, context=None, *, request=None, status=200, headers=()):
        """Return (UTF-8 HTML bytes, string header pairs, status).

        request is reserved in context and is supplied per render, never through
        Jinja globals. Content-Type and Content-Length are replaced/removed when
        rendering; other headers, including duplicate Set-Cookie, are preserved.
        """
        _name(name)
        if (
            type(status) is not int
            or not 200 <= status <= 599
            or status in (204, 205, 304)
        ):
            raise ValueError("Rendered HTML requires a body-bearing final HTTP status")
        if context is not None and not isinstance(context, Mapping):
            raise TypeError("Template context must be a mapping")
        values = dict(context) if context is not None else {}
        if "request" in values:
            raise ValueError("request is reserved; pass it as a render keyword")
        values["request"] = request
        response_headers = [
            (key, value)
            for key, value in headers
            if key.lower() not in ("content-type", "content-length")
        ]
        response_headers.append(("content-type", "text/html; charset=utf-8"))
        if self._slots.locked():
            raise TemplateBusy("Concurrent template rendering limit exceeded")
        async with self._slots, asyncio.timeout(self.timeout):
            template = self.env.get_template(name)
            output = bytearray()
            # Explicitly close the async generator on limits, errors, and cancellation.
            async with aclosing(template.generate_async(values)) as chunks:
                async for chunk in chunks:
                    encoded = chunk.encode("utf-8")
                    if len(output) + len(encoded) > self.max_render_bytes:
                        raise TemplateTooLarge(
                            "Rendered template exceeds max_render_bytes"
                        )
                    output.extend(encoded)
            return bytes(output), response_headers, status

    def template(self, name):
        """Render mapping results and successful mapping response tuples.

        Bytes, strings, lists, ASGI callables, non-2xx responses, and 204/205 tuples
        pass through unchanged. Handler execution is never retried.
        """
        _name(name)

        def decorate(handler):
            @wraps(handler)
            async def wrapped(request, *args, **kwargs):
                result = await handler(request, *args, **kwargs)
                if callable(result):
                    return result
                context, headers, status = result, (), 200
                if isinstance(result, tuple):
                    if len(result) != 3:
                        return result
                    context, headers, status = result
                    if not 200 <= status < 300 or status in (204, 205):
                        return result
                if not isinstance(context, Mapping):
                    return result
                return await self.render(
                    name, context, request=request, headers=headers, status=status
                )

            return wrapped

        return decorate
