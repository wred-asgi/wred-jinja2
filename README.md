# wred-jinja2

Async Jinja HTML rendering for Wred 0.14–0.16, Python 3.11+.
Follows the [extension contract v1.1](https://github.com/wred-asgi/.github/blob/main/EXTENSIONS.md)
without changes to Wred's core.

Install from PyPI

```sh
pip install wred-jinja2
```

```python
from wred import App
from wred_jinja2 import Templates

app = App()
templates = Templates("templates")


@app.route("/hello/{name}")
@templates.template("hello.html")
async def hello(request, name):
    return {"name": name}
```

`templates/hello.html`:

```html
<!doctype html>
<title>Hello</title>
<h1>Hello, {{ name }}!</h1>
```

Jinja escapes `name` by default. The rendered response is UTF-8 bytes with
`Content-Type: text/html; charset=utf-8`, so Wred sends HTML without JSON encoding.
`request` is available in templates and belongs to that render only.

## API

`Templates(directory=None, *, loader=None, auto_reload=False, cache_size=400,
max_render_bytes=1024*1024, max_concurrent_renders=32, timeout=5.0)` creates one
async-enabled Jinja environment. Supply exactly one directory/search-path list or
Jinja `BaseLoader` (for example `PackageLoader`, `DictLoader`, or `ChoiceLoader`).

Autoescaping is enabled for **all template names**, including extensionless names.
Missing variables raise `jinja2.UndefinedError` through `StrictUndefined`. Configure
`templates.env.filters`, `.tests`, and application-wide `.globals` before loading
any templates. Async filters and functions are awaited automatically. Never put
request data into environment globals or modify the environment while serving.

Render directly when the template or response status is selected in a handler:

```python
@app.route("/missing")
async def missing(request):
    return await templates.render(
        "missing.html",
        {"message": "Page not found"},
        request=request,
        status=404,
        headers=[("cache-control", "no-store")],
    )
```

`render(name, context=None, *, request=None, status=200, headers=())` returns
`(html_bytes, headers, status)`. Context must be a mapping. The top-level mapping
is copied; nested application objects are not copied. The `request` context key
is reserved: supply the `request=` argument instead. Status must be a final status
that permits a body (200–599, excluding 204, 205, and 304).

`@templates.template(name)` renders a mapping, or a `(mapping, headers, status)`
tuple with a successful status permitting a body. It preserves tuple status and
all header pairs except `Content-Type` and `Content-Length`, which are replaced
or removed for the new representation. Duplicate headers such as `Set-Cookie`
survive. Avoid supplying precomputed ETags/digests for an unrendered context.

Bytes, strings, lists, callable ASGI responses, error/redirect tuples, and 204/205
tuples pass through unchanged. A bare string keeps Wred's normal JSON behavior;
return a mapping or use `render()` to produce HTML. Use direct rendering for an
HTML error page. Handlers run at most once, and errors/cancellation propagate.

## Composition

Keep `@app.route` outermost. Put authentication, authorization, and quotas outside
caching. To cache rendered HTML, put `@cache.cache(...)` outside
`@templates.template(...)`. Never use public caching for user-specific pages;
private keys must include every identity/tenant/representation input. Responses
that set cookies bypass `wred-cache` automatically.

Input validation and pagination can go inside the template decorator and forward
their injected arguments to the handler normally. If using Pydantic response
validation for a context model, put it **inside** the template decorator so it
validates the context before HTML rendering. That validator also advertises a JSON
response schema: for HTML OpenAPI documentation, validate the context in the handler
and use an explicit HTML definition instead. The template decorator preserves metadata;
it does not infer OpenAPI response definitions. With `wred-pydantic`, describe
HTML explicitly:

```python
from wred_pydantic import operation


@app.route("/about")
@templates.template("about.html")
@operation(
    responses={
        200: {
            "description": "About page",
            "content": {"text/html": {"schema": {"type": "string"}}},
        }
    }
)
async def about(request):
    return {"title": "About"}
```

Put `wred-errors.handle_errors` outside rendering to map template failures to
application responses. A `TemplateBusy` could map to 503 and `TimeoutError` to
504; choose your own error policy. No response is sent until rendering succeeds.

## Production

- Create one `Templates` per worker. The compiled-template cache is bounded and
  automatic file reload is disabled. Use `auto_reload=True` during development.
- Call synchronous `templates.preload("hello.html", "base.html")` during worker
  startup to compile known templates and fail early on missing/syntax errors.
  List included/imported/inherited templates too, and size the cache for the warm
  set. Dynamic includes or cache eviction can still cause a cache miss.
- Jinja's loaders, compilation, and synchronous template code are synchronous.
  Async rendering awaits async helpers; it does not move CPU work or filesystem
  reads off the event loop. Use local/package templates, preload the working set,
  and keep filters lightweight. Remote/blocking custom loaders need an application
  caching strategy. In-memory application fixtures use `DictLoader`.
- Rendering buffers at most `max_render_bytes` of output before returning a native
  Wred response. UTF-8 bytes are counted, not characters; excess raises
  `TemplateTooLarge`. Context objects, compiled templates, individual Jinja chunks,
  and the final immutable byte copy require additional memory. Bound query/data
  sizes before rendering; this is not a whole-process memory limit or a streaming API.
- At most `max_concurrent_renders` renders can be active per instance. Excess
  concurrent renders raise `TemplateBusy` immediately instead of growing a queue.
  `timeout` bounds cooperative async work; blocking code cannot be forcibly
  interrupted. Apply ingress concurrency and request deadlines as well.
- Templates are **trusted application code**, not a sandbox for user uploads.
  Accept user data in context, never as template source or unrestricted names.
  Keep templates separate from writable uploads. Jinja's explicit `safe` filter,
  `Markup`, and template autoescape overrides remain trusted-author escape hatches;
  autoescaping does not sanitize JavaScript, URLs, or already-marked-safe HTML.
- This package owns no sockets or background workers and requires no shutdown hook.
  Async helpers own their own resources. Test representative templates/data under
  sustained load before setting capacity/SLOs. Pin and audit deployment dependencies.

Run `pytest` after installing `.[test]`. The organization workflow additionally
builds wheels/sdists, tests the installed distributions, checks cross-extension
composition, and audits dependencies on supported Python/Wred versions.

## Validation record (2026-11-01)

The initial package passed 23 focused tests and the organization HTML-composition
check. The full nine-extension suite ran from built wheels outside the source
checkouts: 261 passed on Python 3.14 / Wred 0.15, and 260 passed on Python 3.11 /
Wred 0.14 with minimum runtime dependencies. The skips were SQLite's intentional
single-writer concurrency exclusion and, on 0.14, the 0.15-only query contract.
Both runs used real Redis, PostgreSQL, and MongoDB services; wheels and sdists
built, dependency resolution passed, and advisory scans found no known Python
dependency vulnerabilities at that time. Jinja was 3.1.6 in both environments.
