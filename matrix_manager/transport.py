"""HTTP transport and errors safe to show to the operator."""

import http.client
import ipaddress
import json
import re
import urllib.error
import urllib.parse
import urllib.request


class ManagerError(Exception):
    """An error safe to show to the operator."""

    def __init__(self, message, exit_code=1, *, kind=None, outcome=None, result=None):
        super().__init__(message)
        self.exit_code = exit_code
        self.kind = kind or {1: "operation_failed", 2: "invalid_input", 3: "cancelled",
                             4: "not_found", 5: "conflict", 6: "access_denied",
                             7: "verification_incomplete"}.get(exit_code, "operation_failed")
        self.outcome = outcome or ("accepted" if exit_code == 7 else "failed")
        self.result = result

    def as_record(self):
        return {"message": str(self), "code": self.exit_code, "kind": self.kind,
                "outcome": self.outcome, "result": self.result}


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def validate_url(url):
    try:
        parsed = urllib.parse.urlsplit(url)
        _ = parsed.port
    except ValueError:
        raise ManagerError("Invalid Synapse URL.", 2) from None
    if (parsed.scheme not in {"https", "http"} or not parsed.hostname
            or parsed.username is not None or parsed.query or parsed.fragment
            or re.search(r"[\x00-\x20\x7f\\]", url)):
        raise ManagerError("Use an HTTPS Synapse URL or loopback HTTP URL.", 2)
    if parsed.scheme == "http":
        try:
            loopback = ipaddress.ip_address(parsed.hostname).is_loopback
        except ValueError:
            loopback = False
        if not loopback:
            raise ManagerError("Plain HTTP is allowed only on numeric loopback.", 2)
    return url.rstrip("/")


def synapse_request(url, method, path, token=None, body=None, timeout=30):
    headers = {"Accept": "application/json"}
    if token:
        headers["Authorization"] = "Bearer " + token
    if body is not None:
        headers["Content-Type"] = "application/json"
    address = validate_url(url) + path
    request = urllib.request.Request(
        address, data=None if body is None else json.dumps(body).encode(),
        headers=headers, method=method,
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
    try:
        try:
            response = opener.open(request, timeout=timeout)
        except urllib.error.HTTPError as error:
            response = error
        with response:
            data = response.read(8 * 1024 * 1024 + 1)
            status = response.code
            retry_after = response.headers.get("Retry-After")
    except (OSError, http.client.HTTPException) as error:
        note = " Check account state before retrying." if method != "GET" else ""
        kind = "timeout" if isinstance(error, TimeoutError) or isinstance(getattr(error, "reason", None), TimeoutError) else "connection"
        raise ManagerError("Could not complete the Synapse request." + note, kind=kind,
                           outcome="unknown" if method != "GET" else "failed") from None
    if len(data) > 8 * 1024 * 1024:
        raise ManagerError("Synapse response exceeded the size limit.", kind="invalid_response",
                           outcome="unknown" if method != "GET" else "failed")
    try:
        payload = json.loads(data)
    except (ValueError, UnicodeError):
        if 200 <= status < 300:
            raise ManagerError("Synapse returned invalid JSON.", kind="invalid_response",
                               outcome="unknown" if method != "GET" else "failed") from None
        payload = {}
    if not isinstance(payload, dict):
        raise ManagerError("Synapse returned an unexpected response.", kind="invalid_response",
                           outcome="unknown" if method != "GET" else "failed")
    delay = payload.get("retry_after_ms")
    if retry_after and retry_after.isascii() and retry_after.isdigit() and len(retry_after) < 7:
        delay = int(retry_after) * 1000
    return {"status": status, "body": payload, "retry_after_ms": delay}
