"""Remote control of a running profile's pages.

runner.py starts `serve()` next to the browser. It listens on 127.0.0.1 on a
random port, requires a random per-launch token, and announces itself on
stdout as "CONTROL:<port>:<token>" so the launcher can forward API calls.
"""

from __future__ import annotations

import base64
import contextvars
import os
import re
import secrets
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

from aiohttp import web

ALLOWED_SCHEMES = ("http", "https", "about")
MAX_FULL_PAGE_HEIGHT = 16_384
MAX_TEXT = 40_000
TOKEN_HEADER = "X-Control-Token"
# os.pathsep-separated folders the "upload" action may read from. Unset = uploads disabled,
# so a caller of the API cannot hand arbitrary local files to a web page.
UPLOAD_DIRS_ENV = "FOXPROFILE_UPLOAD_DIRS"
TAB_ACTIONS = ("tabs", "tab_new", "tab_select", "tab_close")

# The page a request named with its "tab" param. Each control request runs in its own
# task, so concurrent callers aiming at different tabs never see each other's page.
_target: contextvars.ContextVar[Any] = contextvars.ContextVar("target_page", default=None)


class ControlError(Exception):
    pass


_SCHEME = re.compile(r"^([a-zA-Z][a-zA-Z0-9+.-]*):(.*)$", re.S)


def _check_url(url: str) -> str:
    url = url.strip()
    # "%66ile:" or "java%73cript:" would miss _SCHEME and get https:// prepended;
    # decode a percent-encoded scheme and check it like any other.
    colon = url.find(":")
    slash = url.find("/")
    if colon != -1 and "%" in url[:colon] and (slash == -1 or colon < slash):
        decoded_scheme = unquote(url[:colon]).lower()
        if decoded_scheme not in ALLOWED_SCHEMES:
            raise ControlError(f"URL scheme '{decoded_scheme}' is not allowed")

    match = _SCHEME.match(url)
    # "localhost:8080/x" looks like a scheme but is host:port; bare hosts get https.
    if not match or re.match(r"\d+(/|$)", match.group(2)):
        url = "https://" + url
    try:
        parsed = urlparse(url)
        host = parsed.hostname
    except ValueError as e:  # e.g. an unclosed IPv6 bracket: "[::1"
        raise ControlError(f"Malformed URL: {e}") from e
    scheme = parsed.scheme.lower()
    if scheme in ("http", "https") and not host:
        # Older Python versions parse "https://[]" without raising.
        raise ControlError("Malformed URL: no host")
    if scheme not in ALLOWED_SCHEMES:
        # file:, view-source:, chrome: etc. would let a remote caller read
        # local files or browser internals through the snapshot.
        raise ControlError(f"URL scheme '{scheme}' is not allowed")
    if scheme == "about" and url.lower() != "about:blank":
        # about:config, about:logins etc. expose or change browser internals.
        raise ControlError("Only about:blank is allowed among about: pages")
    return url


def _upload_root(folder: str) -> Path:
    """An allowed upload folder, resolved. A folder on a drive that is gone (an unplugged USB
    disk) makes resolve() raise on Windows; fall back to the absolute path so the other
    folders keep working instead of every upload failing."""
    try:
        return Path(folder).resolve()
    except OSError:
        return Path(os.path.abspath(folder))


def _check_upload_files(files: list[str]) -> list[str]:
    """Absolute paths of `files`, each a regular file inside an allowed upload folder."""
    roots = [
        _upload_root(d) for d in os.environ.get(UPLOAD_DIRS_ENV, "").split(os.pathsep) if d.strip()
    ]
    if not roots:
        raise ControlError(
            f"File upload is disabled: set {UPLOAD_DIRS_ENV} to the allowed folder(s)"
        )
    if not files:
        raise ControlError("No files given")
    checked = []
    for name in files:
        path = Path(name).resolve()  # resolves symlinks and ".." before the folder check
        if not path.is_file():
            raise ControlError(f"Not a file: {name}")
        if not any(path.is_relative_to(root) for root in roots):
            raise ControlError(f"File is outside the allowed upload folders: {name}")
        checked.append(str(path))
    return checked


def _url_key(url: str) -> tuple[str, str, str]:
    """Scheme, host and path of a URL; query, fragment and a trailing slash do not tell tabs apart."""
    parsed = urlparse(url.strip())
    return parsed.scheme.lower(), parsed.netloc.lower(), parsed.path.rstrip("/")


def _truncate(text: str, limit: int) -> tuple[str, bool]:
    if len(text) <= limit:
        return text, False
    return text[:limit], True


class PageController:
    """Executes control actions against a Playwright BrowserContext."""

    def __init__(self, context: Any) -> None:
        self._context = context
        self._current: Any = None

    # --- page selection ---------------------------------------------------

    def _open_pages(self) -> list[Any]:
        return [p for p in self._context.pages if not p.is_closed()]

    async def _page(self) -> Any:
        target = _target.get()
        if target is not None:
            return target
        pages = self._open_pages()
        if self._current is not None and not self._current.is_closed():
            return self._current
        if pages:
            self._current = pages[-1]
            return self._current
        self._current = await self._context.new_page()
        return self._current

    def _find_tab(self, tab: int | str) -> Any:
        """A tab by index, or the first whose URL matches (see _url_key)."""
        pages = self._open_pages()
        if isinstance(tab, int) or str(tab).strip().isdigit():
            index = int(tab)
            if not 0 <= index < len(pages):
                raise ControlError(f"No tab at index {index}")
            return pages[index]
        want = _url_key(str(tab))
        for page in pages:
            if _url_key(page.url) == want:
                return page
        raise ControlError(f"No tab with URL {tab}")

    async def _describe(self, page: Any) -> dict[str, Any]:
        return {"url": page.url, "title": await page.title()}

    # --- actions ----------------------------------------------------------

    async def navigate(self, url: str, wait_until: str = "load", timeout: int = 45_000) -> dict[str, Any]:
        page = await self._page()
        await page.goto(_check_url(url), wait_until=wait_until, timeout=timeout)
        return await self._describe(page)

    async def back(self) -> dict[str, Any]:
        page = await self._page()
        await page.go_back()
        return await self._describe(page)

    async def snapshot(self, max_chars: int = MAX_TEXT) -> dict[str, Any]:
        """Accessibility tree of the page: roles, names and text, compact."""
        page = await self._page()
        aria = await page.locator("body").aria_snapshot()
        aria, truncated = _truncate(aria, max_chars)
        return {**await self._describe(page), "snapshot": aria, "truncated": truncated}

    async def text(self, selector: str = "body", max_chars: int = MAX_TEXT) -> dict[str, Any]:
        page = await self._page()
        content = await page.locator(selector).first.inner_text()
        content, truncated = _truncate(content, max_chars)
        return {"text": content, "truncated": truncated}

    async def click(self, selector: str, timeout: int = 10_000) -> dict[str, Any]:
        page = await self._page()
        await page.locator(selector).first.click(timeout=timeout)
        return await self._describe(page)

    async def type(
        self,
        selector: str,
        text: str,
        submit: bool = False,
        clear: bool = True,
        timeout: int = 10_000,
    ) -> dict[str, Any]:
        page = await self._page()
        field = page.locator(selector).first
        if clear:
            await field.fill(text, timeout=timeout)
        else:
            await field.press_sequentially(text, timeout=timeout)
        if submit:
            await field.press("Enter")
        return await self._describe(page)

    async def press(self, key: str, selector: str | None = None) -> dict[str, Any]:
        page = await self._page()
        if selector:
            await page.locator(selector).first.press(key)
        else:
            await page.keyboard.press(key)
        return await self._describe(page)

    async def click_at(self, x: float, y: float) -> dict[str, Any]:
        """Click viewport coordinates, as seen on a screenshot of the active tab."""
        page = await self._page()
        await page.mouse.click(x, y)
        return await self._describe(page)

    async def keyboard_type(self, text: str) -> dict[str, Any]:
        """Type into whatever element has focus."""
        page = await self._page()
        await page.keyboard.type(text)
        return await self._describe(page)

    async def wait_for(self, selector: str, timeout: int = 15_000) -> dict[str, Any]:
        page = await self._page()
        await page.locator(selector).first.wait_for(timeout=timeout)
        return await self._describe(page)

    async def screenshot(self, full_page: bool = False) -> dict[str, Any]:
        page = await self._page()
        if full_page:
            height = await page.evaluate("() => document.documentElement.scrollHeight")
            if height > MAX_FULL_PAGE_HEIGHT:
                raise ControlError(
                    f"Page is {height}px tall; full-page screenshots are limited to "
                    f"{MAX_FULL_PAGE_HEIGHT}px. Scroll and take viewport screenshots instead.",
                )
        png = await page.screenshot(full_page=full_page, type="png")
        return {**await self._describe(page), "png_base64": base64.b64encode(png).decode()}

    async def evaluate(self, script: str) -> dict[str, Any]:
        page = await self._page()
        return {"result": await page.evaluate(script)}

    async def upload(
        self,
        files: list[str],
        trigger: str | None = None,
        input_selector: str | None = None,
        timeout: int = 15_000,
    ) -> dict[str, Any]:
        """Attach local files: click `trigger` (a button that opens the file chooser) or
        set them straight on an <input type=file> matched by `input_selector`."""
        if bool(trigger) == bool(input_selector):
            raise ControlError("Give exactly one of 'trigger' or 'input_selector'")
        paths = _check_upload_files(files)
        page = await self._page()
        if input_selector:
            await page.locator(input_selector).first.set_input_files(paths, timeout=timeout)
        else:
            async with page.expect_file_chooser(timeout=timeout) as chooser_info:
                await page.locator(trigger).first.click(timeout=timeout)
            chooser = await chooser_info.value
            await chooser.set_files(paths)
        return {**await self._describe(page), "files": len(paths)}

    async def tabs(self) -> dict[str, Any]:
        current = await self._page()
        pages = self._open_pages()
        return {
            "tabs": [
                {"index": i, "url": p.url, "title": await p.title(), "active": p is current}
                for i, p in enumerate(pages)
            ],
        }

    async def tab_new(self, url: str | None = None) -> dict[str, Any]:
        self._current = await self._context.new_page()
        if url:
            await self._current.goto(_check_url(url))
        return await self.tabs()

    async def tab_select(self, index: int) -> dict[str, Any]:
        pages = self._open_pages()
        if not 0 <= index < len(pages):
            raise ControlError(f"No tab at index {index}")
        self._current = pages[index]
        await self._current.bring_to_front()
        return await self.tabs()

    async def tab_close(self, index: int) -> dict[str, Any]:
        pages = self._open_pages()
        if not 0 <= index < len(pages):
            raise ControlError(f"No tab at index {index}")
        if len(pages) == 1:
            # Closing the last tab closes the profile's browser.
            raise ControlError("Cannot close the last tab; stop the profile instead")
        await pages[index].close()
        self._current = None
        return await self.tabs()

    ACTIONS = (
        "navigate",
        "back",
        "snapshot",
        "text",
        "click",
        "type",
        "press",
        "click_at",
        "keyboard_type",
        "wait_for",
        "screenshot",
        "evaluate",
        "upload",
        "tabs",
        "tab_new",
        "tab_select",
        "tab_close",
    )

    async def dispatch(self, action: str, params: dict[str, Any]) -> Any:
        if action not in self.ACTIONS:
            raise ControlError(f"Unknown action '{action}'")
        params = dict(params)
        # "tab": act on that tab without making it the active one or bringing it to the front.
        tab = params.pop("tab", None)
        reset = None
        if tab is not None and action not in TAB_ACTIONS:
            reset = _target.set(self._find_tab(tab))
        try:
            return await getattr(self, action)(**params)
        except TypeError as e:
            raise ControlError(f"Invalid parameters for '{action}': {e}") from e
        finally:
            if reset is not None:
                _target.reset(reset)


def build_app(controller: PageController, token: str) -> web.Application:
    async def handle(request: web.Request) -> web.Response:
        if not secrets.compare_digest(request.headers.get(TOKEN_HEADER, ""), token):
            return web.json_response({"ok": False, "error": "unauthorized"}, status=401)
        try:
            body = await request.json()
            result = await controller.dispatch(body.get("action", ""), body.get("params") or {})
        except ControlError as e:
            return web.json_response({"ok": False, "error": str(e)}, status=400)
        except Exception as e:  # Playwright timeouts, navigation errors, JS errors
            message = " ".join(str(e).split())
            if "Call log:" in message:
                message = message.split("Call log:", 1)[0].strip()
            return web.json_response(
                {"ok": False, "error": f"{type(e).__name__}: {message[:500]}"},
                status=422,
            )
        return web.json_response({"ok": True, "result": result})

    app = web.Application(client_max_size=4 * 1024 * 1024)
    app.router.add_post("/action", handle)
    return app


async def serve(context: Any) -> tuple[web.AppRunner, int, str]:
    """Start the control server for a context. Returns (runner, port, token)."""
    token = secrets.token_urlsafe(24)
    runner = web.AppRunner(build_app(PageController(context), token), access_log=None)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    return runner, port, token
