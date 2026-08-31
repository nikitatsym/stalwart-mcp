import httpx

from .config import get_settings


class APIError(Exception):
    def __init__(self, status: int, method: str, path: str, body):
        self.status = status
        self.method = method
        self.path = path
        self.body = body
        super().__init__(f"{method} {path} -> {status}: {body}")


class JmapMethodError(APIError):
    """A JMAP method call returned an error response."""

    def __init__(self, method: str, error: dict):
        super().__init__(400, "JMAP", method, error)


JMAP_CORE = "urn:ietf:params:jmap:core"
JMAP_PRINCIPALS = "urn:ietf:params:jmap:principals"
JMAP_MAIL = "urn:ietf:params:jmap:mail"
JMAP_QUOTA = "urn:ietf:params:jmap:quota"
STALWART = "urn:stalwart:jmap"

DEFAULT_USING = [JMAP_CORE, JMAP_PRINCIPALS, STALWART]


class StalwartClient:
    def __init__(
        self,
        base_url: str | None = None,
        token: str | None = None,
    ):
        s = get_settings()
        self._base = (base_url or s.stalwart_url).rstrip("/")
        self._token = token or s.stalwart_token
        self._http = httpx.Client(
            base_url=self._base,
            headers={"Authorization": f"Bearer {self._token}"},
            timeout=30.0,
            follow_redirects=True,
        )
        self._session: dict | None = None

    def _handle(self, r: httpx.Response):
        if r.status_code >= 400:
            try:
                body = r.json()
            except ValueError:
                # JSONDecodeError and non-UTF8 UnicodeDecodeError are both ValueError
                body = r.text
            raise APIError(r.status_code, r.request.method, str(r.url), body)
        if r.status_code == 204 or not r.content:
            return None
        return r.json()

    def _handle_text(self, r: httpx.Response) -> str | None:
        if r.status_code >= 400:
            try:
                body = r.json()
            except ValueError:
                # JSONDecodeError and non-UTF8 UnicodeDecodeError are both ValueError
                body = r.text
            raise APIError(r.status_code, r.request.method, str(r.url), body)
        if r.status_code == 204 or not r.content:
            return None
        return r.text

    def get(self, path: str, **kwargs):
        return self._handle(self._http.get(path, **kwargs))

    def get_text(self, path: str, **kwargs) -> str | None:
        return self._handle_text(self._http.get(path, **kwargs))

    def post(self, path: str, **kwargs):
        return self._handle(self._http.post(path, **kwargs))

    def put(self, path: str, **kwargs):
        return self._handle(self._http.put(path, **kwargs))

    def patch(self, path: str, **kwargs):
        return self._handle(self._http.patch(path, **kwargs))

    def delete(self, path: str, **kwargs):
        return self._handle(self._http.delete(path, **kwargs))

    # ── JMAP (Stalwart >= 0.16 management surface) ────────────────────

    def jmap_session(self) -> dict:
        if self._session is None:
            self._session = self._handle(self._http.get("/.well-known/jmap"))
        return self._session

    def account_id(self) -> str:
        session = self.jmap_session()
        primaries = session.get("primaryAccounts", {})
        for urn in (JMAP_PRINCIPALS, JMAP_CORE, JMAP_MAIL):
            if urn in primaries:
                return primaries[urn]
        accounts = session.get("accounts", {})
        if accounts:
            return next(iter(accounts))
        raise APIError(500, "GET", "/.well-known/jmap", "no JMAP account available for this token")

    def jmap(self, method_calls: list, using: list | None = None) -> list:
        """POST a JMAP request; return methodResponses, raising on method errors."""
        body = {"using": using or DEFAULT_USING, "methodCalls": method_calls}
        result = self._handle(self._http.post("/jmap", json=body))
        responses = result.get("methodResponses", [])
        for name, payload, _tag in responses:
            if name == "error":
                raise JmapMethodError(method_calls[0][0], payload)
        return responses

    def jmap_one(self, method: str, args: dict, using: list | None = None):
        """Call a single JMAP method and return its response arguments."""
        acct = self.account_id()
        args = {"accountId": acct, **args}
        responses = self.jmap([[method, args, "c0"]], using=using)
        return responses[0][1] if responses else None

    def upload(self, data: bytes, content_type: str = "message/rfc822") -> dict:
        """Upload a blob via the JMAP upload endpoint; returns {blobId, size, type}."""
        session = self.jmap_session()
        url = session["uploadUrl"].replace("{accountId}", self.account_id())
        r = self._http.post(url, content=data, headers={"Content-Type": content_type})
        return self._handle(r)
