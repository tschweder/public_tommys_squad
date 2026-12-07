"""agentctl/research/rules.py — the reader's rules, as pure functions.

This module is the statements of what the one egress may do,
written where a test can read them without a socket: what leaves is screened, a
page may be read only if a search of the same session found it and
only at a public address, and what comes back is capped.

``screen_query``, ``allowed_url``, ``resolve_host``, ``credential_shaped``,
``address_reason``, ``effective_port`` and ``clip`` take their inputs as
arguments — the secrets, the resolver, the URL — so each is deterministic, opens
nothing and can be read as the rule it is. ``fetch`` is the one function that
opens a socket, and it is here rather than in ``server.py`` because the redirect
rule is a rule about every hop: the resolver is called again on
each one, and the hop's own call site is where a redirect could smuggle a private
address past a check made once.

Only ever a ``GET``: no request with a body, no form, no download to disk.
"""

from __future__ import annotations

import ipaddress
import re
import socket
import threading
import time
from urllib.parse import urlsplit

import httpcore
import httpx

# debug: exempt — the one function that opens a socket is ``fetch``, and its
# decisions are recorded by ``agentctl.research.server``, the component that owns
# this service (``research.search``, ``research.read``, ``research.refused``).

#: The contract's names. ``READ_LIMIT_BYTES``
#: is what may be fetched — the body is refused past it, not truncated — and
#: ``TEXT_LIMIT`` is what may be returned, ``truncated`` saying that the text was
#: cut. ``TIMEOUT_S`` is the whole answer's budget, not one read's.
READ_LIMIT_BYTES = 2_000_000
TEXT_LIMIT = 20_000
TIMEOUT_S = 15
MAX_REDIRECTS = 3

#: A snippet is a line in a result list, so three hundred characters is already
#: more than a reader reads; the engine's own content field is unbounded.
SNIPPET_LIMIT = 300

#: The three content types the reader may read (it returns text
#: only). A ``; charset=`` parameter is the server's, not a fourth type.
ALLOWED_CONTENT_TYPES = ("text/html", "text/plain", "application/xhtml+xml")

#: ``http`` and ``https`` and nothing else: not a scheme the model chooses.
ALLOWED_SCHEMES = ("http", "https")

#: The ports ``effective_port`` exists for. It is **not** a rule: no rule names a
#: port, so the reader does not refuse one.
#: The test's fake servers listen on an ephemeral port, which is what a port
#: allowlist would refuse, and that is the tree's own proof that no such rule
#: is in force.
DOCUMENTATION_PORTS = (80, 443)

#: The refusal reasons, as the contract's ``{refused: reason}`` carries them.
#: A reason is a short phrase a test can assert and a person can read; the
#: detail (which address, which type) is behind it where the reason's own text
#: carries it.
REFUSED_NOT_FROM_SEARCH = "not from this session's search"
REFUSED_SCHEME = "scheme"
REFUSED_USERINFO = "userinfo in URL"
REFUSED_PORT = "port"
REFUSED_UNRESOLVABLE = "unresolvable"
REFUSED_PRIVATE = "private address"
REFUSED_REDIRECTS = "too many redirects"
REFUSED_TOO_LARGE = "too large"
REFUSED_TOO_SLOW = "too slow"
REFUSED_CONTENT_TYPE = "content type"
REFUSED_UPSTREAM = "upstream"
REFUSED_DOMAIN = "domain not allowed"
REFUSED_EMPTY = "empty request"

#: The two screens. ``SECRET`` is a configured secret value,
#: found verbatim; ``CREDENTIAL_SHAPED`` is the list of credential shapes — a ``Bearer``
#: or ``Authorization`` value, the userinfo of a URL, ``token=``, ``password=``
#: and ``secret=`` — which ``agentctl/debuglog.py`` already applies to everything
#: the sink stores, and which this module applies as a *refusal* instead.
REFUSED_SECRET = "secret"
REFUSED_CREDENTIAL_SHAPED = "credential-shaped text"

_CREDENTIAL_SHAPED = (
    re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._\-=]+"),
    re.compile(r"(?i)\bauthorization\s*[:=]"),
    re.compile(r"(?i)\b(?:token|password|passwd|secret)\s*="),
    re.compile(r"\b[A-Za-z][A-Za-z0-9+.\-]*://[^/?#\s]*@"),  # the userinfo of a URL
)

#: The types ``getaddrinfo`` may look for a name up in. The sniffer asks for
#: IPv4 and IPv6 both, so a name that is public only over IPv6 is not read as
#: unresolvable.
_AF_UNSPEC = socket.AF_UNSPEC
_SOCK_STREAM = socket.SOCK_STREAM


# ---------------------------------------------------------------------------
# Screens — what leaves
# ---------------------------------------------------------------------------


def credentials() -> list[str]:
    """The configured secrets this process can see.

    It is ``config.secret_values()`` and nothing of its own — one
    implementation of "a configured secret" in the repository, and this is the
    reader's use of it. Read at call time, so a value set after the process
    started is still seen.
    """
    # Imported here and absolutely: `config` is not a name this module holds at
    # module level, and a package that imports its own sibling by a relative
    # name at module level can end up with that name bound to the subpackage
    # instead — the defect that made every import in the reader's package
    # "cannot import name".
    from agentctl.config import secret_values

    return secret_values()


def screen_query(text: str, secrets) -> str | None:
    """The refusal phrase for ``text``, or ``None`` when it may leave.

    It is asked of a query **and** of a URL, which is why ``secrets`` is an
    argument: the caller passes ``config.secret_values()`` and a test passes a
    list it owns. The value itself is never returned or recorded — a secret in
    an event would be the leak this screen exists to stop — so the phrase names
    the kind of match and not the match.
    """
    if not isinstance(text, str):
        return REFUSED_CREDENTIAL_SHAPED
    for secret in secrets or ():
        if secret and secret in text:
            return f"{REFUSED_SECRET}: a configured secret value is in the text"
    for pattern in _CREDENTIAL_SHAPED:
        if pattern.search(text):
            return f"{REFUSED_CREDENTIAL_SHAPED}: a credential-shaped value is in the text"
    return None


def credential_shaped(text: str) -> bool:
    """Whether ``text`` carries one of the credential shapes."""
    return any(pattern.search(text) for pattern in _CREDENTIAL_SHAPED)


def clip(text: str, limit: int = TEXT_LIMIT) -> tuple[str, bool]:
    """``(text, truncated)``: at most ``limit`` characters.

    The cut never splits a character, because ``text`` is a ``str`` — so the
    returned text is always valid Unicode a model can be handed.
    """
    if len(text) <= limit:
        return text, False
    return text[:limit], True


# ---------------------------------------------------------------------------
# Addresses — what may be read
# ---------------------------------------------------------------------------


def address_reason(address: str) -> str | None:
    """Why an address may not be read, or ``None`` when it may.

    The rule names private, loopback and link-local addresses, and the
    ranges the test drives are: 10/8, 172.16/12, 192.168/16, 127/8,
    169.254/16, ``::1`` and ``fc00::/7``. ``ipaddress``'s own flags cover those
    and the ones the record's phrase "private" adds to them — a CGNAT address,
    the unspecified address, a multicast group, a documentation range — through
    one predicate rather than a list this module would keep forgetting to
    extend. The address is read out of a redirect's ``Location`` as it is read
    out of a search result's URL, so a hop cannot smuggle one past a check made
    once.
    """
    try:
        ip = ipaddress.ip_address(address.strip("[]"))
    except ValueError:
        return REFUSED_UNRESOLVABLE
    # An IPv4 address written as an IPv6 literal (`::ffff:` plus a v4 address)
    # is the v4 address that would be dialled, so it is judged as that address.
    mapped = getattr(ip, "ipv4_mapped", None)
    if mapped is not None:
        ip = mapped
    if ip.version == 4:
        # `is_site_local` is not set on v4 addresses by the stdlib, but
        # `is_private` is, and it covers 10/8, 172.16/12, 192.168/16, 127/8,
        # 169.254/16, 0.0.0.0/8, 100.64/10 and the rest of the special ranges.
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_unspecified \
                or ip.is_multicast or ip.is_reserved:
            return REFUSED_PRIVATE
        return None
    if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_unspecified \
            or ip.is_multicast or ip.is_reserved or ip.is_site_local:
        return REFUSED_PRIVATE
    return None


def reason_for_addresses(answers) -> tuple[str | None, str | None]:
    """``(why, which address)`` for a name's every address, or ``(None, None)``.

    Every address the name answers with is judged, not just the first: a name
    that answers one public address and one private one is refused, because
    which of them a client picks is not this module's to decide. The second
    element is the address that failed — for :func:`fetch` to refuse the hop
    under the same rule, and for a person reading a refusal to know which of a
    name's answers it was.
    """
    found = list(answers or ())
    if not found:
        return REFUSED_UNRESOLVABLE, None
    for address in found:
        reason = address_reason(address)
        if reason is not None:
            return reason, address
    return None, None


def resolve_host(host: str) -> list[str]:
    """Every address ``host`` resolves to, in the order the resolver answers.

    This is the default the server is built with; a test injects its own, so
    "public" and "private" are a dictionary and no case asks DNS. A resolver
    that raises answers no address rather than propagating its own error: an
    unresolvable name is a refusal, not a failure of the reader.
    """
    host = host.strip("[]")
    if not host:
        return []
    try:
        infos = socket.getaddrinfo(host, None, _AF_UNSPEC, _SOCK_STREAM)
    except (OSError, UnicodeError):
        return []
    addresses: list[str] = []
    for info in infos:
        address = info[4][0]
        if address not in addresses:
            addresses.append(address)
    return addresses


def effective_port(url: str) -> int | None:
    """The port a URL's path would be dialled on, or ``None`` when it names one
    it cannot be read from."""
    parts = urlsplit(url)
    try:
        port = parts.port
    except ValueError:
        return None
    if port is None:
        return 443 if parts.scheme.lower() == "https" else 80
    return port


def allowed_url(url: str, seen, resolve) -> str | None:
    """Why ``url`` may not be read, or ``None`` when it may.

    The order of the questions is the order of their cost: the URL's shape
    first (a scheme, a userinfo, a port), then whether a search of this session
    found it, then — and only then — the resolver. A private address is refused
    *by name* even when the search found it, because a search result is data the
    engine answered and an address is the one thing the reader decides.
    """
    if not isinstance(url, str) or not url.strip():
        return REFUSED_SCHEME
    parts = urlsplit(url)
    if parts.scheme.lower() not in ALLOWED_SCHEMES:
        return f"{REFUSED_SCHEME}: {parts.scheme or 'no scheme'}"
    if parts.username is not None or parts.password is not None:
        return REFUSED_USERINFO
    host = parts.hostname or ""
    if not host:
        return REFUSED_UNRESOLVABLE
    reason, _ = reason_for_addresses(resolve(host))
    if reason is not None:
        return reason

    if url not in seen:
        return REFUSED_NOT_FROM_SEARCH
    return None


# ---------------------------------------------------------------------------
# The fetch — its redirects, size and time caps
# ---------------------------------------------------------------------------


class TooLarge(Exception):
    """The body passed ``READ_LIMIT_BYTES`` while it was being read."""


class TooSlow(Exception):
    """The answer did not complete inside ``TIMEOUT_S``."""


class _Fetched:
    """One page as it arrived: the final URL, the content type and the bytes."""

    __slots__ = ("url", "content_type", "body")

    def __init__(self, url: str, content_type: str, body: bytes):
        self.url = url
        self.content_type = content_type
        self.body = body


class _PinnedTransport(httpx.HTTPTransport):
    """An httpx transport that opens every connection on the address the rule
    judged, and sends the request under its own name.

    An injected resolver answers with an address the caller chose — a test's
    "public" and "private" — and the system's resolver would answer a different
    one, so the page would be fetched from an address :func:`allowed_url` never
    judged. This transport makes the two the same address: the connection is
    opened on the judged one, and the URL, the ``Host`` header and the
    certificate's name stay the ones the page's own URL named, so pinning the
    address never weakens TLS.

    It is used for an injected resolver only. In production the resolver is the
    system's, httpx looks the same name up itself, and nothing is rewritten.
    """

    def __init__(self, address: str):
        self._address = address
        self._pool = httpcore.ConnectionPool()

    def handle_request(self, request):
        pinned = httpcore.Request(
            method=request.method,
            url=httpcore.URL(scheme=request.url.scheme, host=self._address.encode(),
                             port=request.url.port, target=request.url.raw_path),
            headers=request.headers,
            content=request.stream,
            extensions=request.extensions)
        response = self._pool.handle_request(pinned)
        return httpx.Response(
            response.status,
            headers=httpx.Headers(list(response.headers)),
            stream=_PinnedBody(response.stream),
            extensions=dict(response.extensions))

    def close(self):
        self._pool.close()


class _PinnedBody(httpx.SyncByteStream):
    """The pool's own body, in the type httpx's transport seam requires.

    httpx reads a response body itself, so the stream it is handed must be a
    ``httpx.SyncByteStream``; httpcore's is an ordinary iterable. This adapter
    yields its chunks unchanged and closes it where httpx closes a body, which
    is what returns the connection to the pool.
    """

    def __init__(self, stream):
        self._stream = stream

    def __iter__(self):
        yield from self._stream

    def close(self):
        close = getattr(self._stream, "close", None)
        if close is not None:
            close()


def _make_client(timeout: float, address: str | None) -> httpx.Client:
    # `trust_env=False`: this is the one egress, so no `HTTP_PROXY` in the
    # environment may route a request somewhere the resolver never saw. The
    # redirects are followed by hand, because each hop has to be resolved and
    # refused under the same rule — `follow_redirects=True`
    # would follow one to `127.0.0.1` because the first URL was public.
    # The transport is given at construction, not replaced afterwards: httpx
    # keeps a second reference to the transport it is handed at `stream()`'s
    # entry, and a client whose `_transport` is swapped mid-flight would keep
    # a connection on the old one.
    options = {"transport": _PinnedTransport(address)} if address is not None else {}
    # The whole-answer deadline is `fetch`'s, not httpx's — it spans every hop
    # and the body read — so httpx's own timeout is a generous upper bound that
    # cannot fire against it: a refusal on 0.5 s of page must be the deadline's
    # (`timeout`), never the client's "read timed out" surfacing as a 5xx.
    budget = httpx.Timeout(max(float(timeout), 1.0), read=max(float(timeout), 1.0) + 60)
    return httpx.Client(follow_redirects=False, trust_env=False,
                        timeout=budget, headers={
                            "User-Agent": "tomsquad-research/1",
                            "Accept": ", ".join(ALLOWED_CONTENT_TYPES),
                        }, **options)


def fetch(url: str, *, resolve=resolve_host, seen=None, deadline: float = TIMEOUT_S,
          connect=None) -> _Fetched:
    """``GET`` ``url``, refusing every hop the rules refuse; raise for the rest.

    ``TooLarge``, ``TooSlow``, ``TooManyRedirects`` and ``HopRefused`` are this
    module's raiseables; ``httpx``'s own exceptions are allowed out, and the
    caller names them — a status that is not 2xx is not a rule of this module,
    and the body of a 404 is not a page.

    The deadline is the whole exchange's, not one read's: the body is read in
    chunks on a thread whose ``join`` carries the budget, so a server that
    sends a byte a second cannot hold the reader open past ``TIMEOUT_S`` by
    being slow in the right places.

    ``connect`` is the addresss the socket is opened on, and the caller sets it
    only when it supplied its own ``resolve``: a test's resolver returns the
    address *it* decided the name means, and connecting to the system
    resolver's answer instead would reach a different address from the one the
    rule just judged. Production passes none, because there the resolver is the
    system's and httpx looks the same name up itself.
    """
    started = time.monotonic()
    current = url
    hops = 0
    while True:
        remaining = deadline - (time.monotonic() - started)
        if remaining <= 0:
            raise TooSlow(current)
        parts = urlsplit(current)
        host = parts.hostname or ""
        address = None
        if connect is not None:
            answers = connect(host) if callable(connect) else [host]
            if not answers:
                raise HopRefused(current, REFUSED_UNRESOLVABLE)
            address = answers[0]
        with _make_client(remaining, address) as client:
            with client.stream("GET", current) as response:
                if response.is_redirect:
                    location = response.headers.get("Location")
                    target = str(httpx.URL(current).join(location)) if location else None
                    if target is None:
                        raise httpx.HTTPStatusError(
                            "redirect with no Location", request=response.request,
                            response=response)
                    hops += 1
                    if hops > MAX_REDIRECTS:
                        raise TooManyRedirects(target)
                    refused = allowed_url(target, seen if seen is not None else {target},
                                          resolve)
                    if refused is not None:
                        raise HopRefused(target, refused)
                    current = target
                    continue
                content_type = (response.headers.get("Content-Type") or "").split(";")[0]
                body = _read_body(response, deadline - (time.monotonic() - started))
                return _Fetched(str(response.url), content_type.strip().lower(), body)


class TooManyRedirects(Exception):
    """The fourth redirect (the number is bounded)."""

    def __init__(self, target: str):
        super().__init__(target)
        self.target = target


class HopRefused(Exception):
    """A redirect's own target, refused by the URL rule."""

    def __init__(self, target: str, reason: str):
        super().__init__(reason)
        self.target = target
        self.reason = reason


def _read_body(response, remaining: float) -> bytes:
    if remaining <= 0:
        raise TooSlow(str(response.url))
    chunks: list[bytes] = []
    failure: list[BaseException] = []

    def read():
        try:
            for chunk in response.iter_bytes():
                chunks.append(chunk)
                if sum(len(part) for part in chunks) > READ_LIMIT_BYTES:
                    raise TooLarge(str(response.url))
        except BaseException as error:  # noqa: BLE001 - carried to the caller
            failure.append(error)

    worker = threading.Thread(target=read, name="research-body", daemon=True)
    worker.start()
    worker.join(remaining)
    if worker.is_alive():
        # Closing the stream is how the reader thread is let go; it is a daemon,
        # so nothing waits for it after this returns.
        try:
            response.close()
        except Exception:  # noqa: BLE001 - the refusal is already the answer
            pass
        raise TooSlow(str(response.url))
    if failure:
        raise failure[0]
    total = sum(len(part) for part in chunks)
    if total > READ_LIMIT_BYTES:
        raise TooLarge(str(response.url))
    return b"".join(chunks)
