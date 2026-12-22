"""UZ-C3 В: the Uzbek text of a refusal.

One small outer ASGI layer.  When the request says ``X-Lang: uz`` and the answer is JSON, a phrase that WE wrote (an error text, the ``message`` of an answer) is replaced as a whole
by its Uzbek twin from ``uz_answers.json``.  Nothing else is touched: not the code, not the numbers, not the order of the keys, not a name or a task text the person typed or we stored.

The layer is added only when ``ALGO_UZ_TEXTS=1`` (see ``install``).  Whatever goes wrong (a bad dictionary, an error while an answer is rewritten) the answer stays Russian, byte for byte.
The same file lives in exam-service and in diagnostic-service.
"""
from __future__ import annotations

import json
import logging
import re
from pathlib import Path
from typing import Any, Optional

log = logging.getLogger("uz_answers")

ENV = "ALGO_UZ_TEXTS"
LANG_HEADER = b"x-lang"
DEFAULT_PATH = Path(__file__).with_name("uz_answers.json")
MAX_BODY = 1_000_000  # an answer bigger than this is not rewritten
MAX_MISSES = 200  # different phrases remembered for the log «uz_miss» (a finite set: LESSONS 335)

_CYRILLIC = re.compile("[А-Яа-яЁё]")
_SLOT = re.compile(r"\{(\d+)\}")
_VALUE_SPANS = re.compile(r"\d+|«[^»]*»|\"[^\"]*\"")
_SEPARATORS = ((",", ":"), (", ", ": "))


class Dictionary:
    """Exact phrases and templates (``{0}``, ``{1}`` are the places of values), checked as a whole at load."""

    def __init__(self, rows: Any) -> None:
        if not isinstance(rows, list) or not rows:
            raise ValueError("the dictionary is not a non-empty list")
        self.exact: dict[str, str] = {}
        self.templates: list[tuple[int, "re.Pattern[str]", str]] = []  # (length of the constant text, pattern, Uzbek template)
        seen: set[str] = set()
        for row in rows:
            if not isinstance(row, dict) or set(row) != {"ru", "uz"} or not all(isinstance(row[k], str) and row[k].strip() for k in ("ru", "uz")):
                raise ValueError("a row is not {ru, uz} with two texts")
            ru, uz = row["ru"], row["uz"]
            if ru in seen:
                raise ValueError("a phrase is twice")
            seen.add(ru)
            if set(_SLOT.findall(ru)) != set(_SLOT.findall(uz)):
                raise ValueError("the places of values of a phrase and of its twin differ")
            if not _SLOT.search(ru):
                self.exact[ru] = uz
                continue
            constant = _SLOT.sub("", ru)
            if not constant.strip():
                raise ValueError("a template without a constant text would take every phrase")
            self.templates.append((len(constant), self._pattern(ru), uz))
        # the longest constant text first: the most definite template wins
        self.templates.sort(key=lambda t: -t[0])

    @staticmethod
    def _pattern(ru: str) -> "re.Pattern[str]":
        out, seen, last = [], set(), 0
        for m in _SLOT.finditer(ru):
            out.append(re.escape(ru[last:m.start()]))
            n = m.group(1)
            out.append(f"(?P=p{n})" if n in seen else f"(?P<p{n}>.+?)")
            seen.add(n)
            last = m.end()
        out.append(re.escape(ru[last:]))
        return re.compile("".join(out), re.DOTALL)

    def find(self, text: str) -> Optional[str]:
        """The Uzbek twin of a whole phrase (values carried over as they are) or ``None``."""
        found = self.exact.get(text)
        if found is not None:
            return found
        for _, pattern, uz in self.templates:
            m = pattern.fullmatch(text)
            if m:
                values = {k[1:]: v for k, v in m.groupdict().items()}
                return _SLOT.sub(lambda s: values[s.group(1)], uz)
        return None


def load_dictionary(path: Optional[Path] = None) -> Dictionary:
    return Dictionary(json.loads(Path(path or DEFAULT_PATH).read_text(encoding="utf-8")))


def _skeleton(text: str) -> str:
    """The head of a phrase for the log: numbers and quoted values cut out, three words at most, and after the first word a word that begins with a capital letter
    (a name typed by a person) is cut out too."""
    words = _VALUE_SPANS.sub("{}", text).split()[:3]
    return " ".join(w if i == 0 or w[:1].islower() or w.startswith("{") else "{}" for i, w in enumerate(words))


def _json_style(raw: bytes) -> Optional[tuple[Any, bool, tuple[str, str]]]:
    """The parsed body and the settings that write it back byte for byte; ``None`` when none does (then the body is left alone)."""
    try:
        data = json.loads(raw)
    except ValueError:
        return None
    for ensure_ascii in (False, True):
        for separators in _SEPARATORS:
            if json.dumps(data, ensure_ascii=ensure_ascii, separators=separators).encode("utf-8") == raw:
                return data, ensure_ascii, separators
    return None


class UzAnswers:
    """Pure ASGI middleware, the outermost one."""

    def __init__(self, app, dictionary: Optional[Dictionary] = None) -> None:
        self.app = app
        self.dictionary = dictionary if dictionary is not None else load_dictionary()
        self._missed: set[str] = set()

    # ── which answers are looked at ────────────────────────────────────────────────────────────
    @staticmethod
    def _wants_uz(scope) -> bool:
        if scope.get("type") != "http" or "/internal/" in scope.get("path", ""):
            return False  # /internal/* is read by another server: never translated
        for name, value in scope.get("headers", ()):
            if name == LANG_HEADER:
                return value.strip().lower() == b"uz"
        return False

    async def __call__(self, scope, receive, send):
        if not self._wants_uz(scope):
            await self.app(scope, receive, send)
            return
        held: list[dict] = []  # [start] while the body is gathered
        chunks: list[bytes] = []
        state = {"mode": "start"}  # start -> hold | pass

        async def intercept(message):
            if state["mode"] == "pass":
                await send(message)
                return
            if state["mode"] == "start":
                if message["type"] != "http.response.start" or not self._candidate(message):
                    state["mode"] = "pass"
                    await send(message)
                    return
                state["mode"] = "hold"
                held.append(message)
                return
            # hold: the body is being gathered
            if message["type"] != "http.response.body":
                await self._release(send, held, chunks, more=True)
                state["mode"] = "pass"
                await send(message)
                return
            chunks.append(message.get("body", b""))
            if sum(map(len, chunks)) > MAX_BODY:
                await self._release(send, held, chunks, more=bool(message.get("more_body")))
                state["mode"] = "pass"
                return
            if message.get("more_body"):
                return
            state["mode"] = "pass"
            await self._finish(scope, send, held[0], b"".join(chunks))

        await self.app(scope, receive, intercept)

    @staticmethod
    def _candidate(start: dict) -> bool:
        """JSON with a known size (so not a stream), not packed, 2xx and 4xx/5xx; the rest goes through at once."""
        status = start.get("status", 0)
        if not (200 <= status < 300 or status >= 400) or status in (204, 205):
            return False
        headers = {k: v for k, v in start.get("headers", ())}
        if not headers.get(b"content-type", b"").lower().lstrip().startswith(b"application/json"):
            return False
        if b"content-encoding" in headers or b"content-disposition" in headers:
            return False
        try:
            return int(headers[b"content-length"]) <= MAX_BODY
        except (KeyError, ValueError):
            return False

    @staticmethod
    async def _release(send, held, chunks, more: bool = False) -> None:
        """Give back what was held, unchanged (the body turned out to be too big or not a plain body)."""
        await send(held[0])
        body = b"".join(chunks)
        await send({"type": "http.response.body", "body": body, "more_body": more})

    async def _finish(self, scope, send, start: dict, body: bytes) -> None:
        status, headers = start["status"], list(start.get("headers", ()))
        try:
            changed = self._rewrite(scope, status, body)
        except Exception:  # noqa: BLE001 - whatever happens inside the layer, the person gets the original answer
            log.exception("uz_answers: an answer could not be rewritten; sent as it was")
            changed = None
        if changed is not None:
            body = changed
            headers = [(k, v) for k, v in headers if k not in (b"content-length", b"content-language")]
            headers += [(b"content-length", str(len(body)).encode()), (b"content-language", b"uz")]
            start = {**start, "headers": headers}
        await send(start)
        await send({"type": "http.response.body", "body": body})

    # ── the rewrite ────────────────────────────────────────────────────────────────────────────
    def _rewrite(self, scope, status: int, raw: bytes) -> Optional[bytes]:
        """The new body or ``None`` when no phrase was replaced."""
        if b'"message"' not in raw and not (status >= 400 and b'"detail"' in raw):
            return None
        styled = _json_style(raw)
        if styled is None:
            return None
        data, ensure_ascii, separators = styled
        if not isinstance(data, dict):
            return None
        where = (self._route(scope), status)  # what the log may say: the route and the status, never the person
        changed = False
        if status >= 400:
            if "detail" in data:
                data["detail"], c = self._walk(data["detail"], where, in_detail=True)
                changed |= c
            if isinstance(data.get("message"), str):
                data["message"], c = self._text(data["message"], where)
                changed |= c
        elif isinstance(data.get("message"), str):
            data["message"], changed = self._text(data["message"], where)
        if not changed:
            return None
        return json.dumps(data, ensure_ascii=ensure_ascii, separators=separators).encode("utf-8")

    def _walk(self, value: Any, where: tuple[str, int], in_detail: bool = False):
        """Strings of a refusal: ``detail`` itself, ``message`` and ``msg`` at any depth; never ``code``, ``loc``, ``input``, ``ctx`` and the like."""
        if isinstance(value, str):
            return self._text(value, where) if in_detail else (value, False)
        if isinstance(value, list):
            changed = False
            for i, item in enumerate(value):
                value[i], c = self._walk(item, where, in_detail=in_detail)
                changed |= c
            return value, changed
        if isinstance(value, dict):
            changed = False
            for key, item in value.items():
                if key in ("code", "loc", "input", "ctx", "type", "url"):
                    continue
                if key in ("message", "msg", "detail"):
                    value[key], c = self._walk(item, where, in_detail=True)
                else:
                    value[key], c = self._walk(item, where, in_detail=False)
                changed |= c
            return value, changed
        return value, False

    def _text(self, text: str, where: tuple[str, int]):
        found = self.dictionary.find(text)
        if found is not None:
            return found, found != text
        if _CYRILLIC.search(text):
            self._miss(text, where)
        return text, False

    def _miss(self, text: str, where: tuple[str, int]) -> None:
        key = _skeleton(text)
        if key in self._missed or len(self._missed) >= MAX_MISSES:
            return
        self._missed.add(key)
        log.warning("uz_miss route=%s status=%s text=%r", where[0], where[1], key)

    @staticmethod
    def _route(scope) -> str:
        route = scope.get("route")
        path = getattr(route, "path", None) or scope.get("path", "")
        return re.sub(r"[0-9a-fA-F-]{8,}|\d+", "*", path)


def install(app) -> bool:
    """Add the layer to ``app`` as the outermost one (call it LAST) when ``ALGO_UZ_TEXTS=1`` and the dictionary is sound; otherwise the service stays Russian.

    Returns whether the layer is on.  A bad dictionary is one ERROR line ``uz_off``, never a failed start.
    """
    import os

    if os.getenv(ENV) != "1":
        return False
    try:
        app.add_middleware(UzAnswers, dictionary=load_dictionary())
    except Exception as exc:  # noqa: BLE001 - no file, bad JSON, a wrong shape: the service works in Russian
        log.error("uz_off: the Uzbek texts are not turned on (%s: %s)", type(exc).__name__, exc)
        return False
    return True
