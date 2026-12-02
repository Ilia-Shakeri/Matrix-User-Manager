"""Use the Synapse admin endpoints for all account changes."""

import re
import time
from urllib.parse import quote, urlencode

from .docker import host_read
from .transport import ManagerError, validate_url


USER_API = "/_synapse/admin/v2/users"
CREATABLE = re.compile(r"[a-z0-9._=/+-]+")
LEGACY_LOCALPART = re.compile(r"[\x21-\x39\x3b-\x7e]+")
BEARER = re.compile(r"[a-zA-Z0-9._~+/-]+=*")
UNCERTAIN_TRANSPORT_ERRORS = {"timeout", "connection", "invalid_response", "process_exit"}
STATES = {
    "deactivate": ("deactivated", True), "reactivate": ("deactivated", False),
    "lock": ("locked", True), "unlock": ("locked", False),
    "suspend": ("suspended", True), "unsuspend": ("suspended", False),
}


def _http_reply(value):
    if (not isinstance(value, dict) or type(value.get("status")) is not int
            or not 100 <= value["status"] <= 599 or not isinstance(value.get("body"), dict)):
        raise ManagerError("Unexpected HTTP response from the worker.", kind="invalid_response")
    return value


class APIError(ManagerError):
    def __init__(self, status, code, method, delay=None):
        self.status = status
        self.code = code
        if code == "M_USER_IN_USE":
            super().__init__("The user already exists.", 5)
        elif status == 409:
            super().__init__("Synapse reported an account state conflict.", 5)
        elif status == 404:
            super().__init__("Account or Synapse endpoint not found.", 4)
        elif status in {401, 403}:
            super().__init__("Synapse denied access. Check the administrator token and server policy.", 6)
        elif status == 429:
            hint = f" Wait at least {delay / 1000:g} seconds." if type(delay) is int and 0 <= delay < 86_400_000 else ""
            super().__init__("Synapse rate limited the request." + hint, kind="rate_limited")
        elif 400 <= status < 500:
            super().__init__(f"Synapse rejected the request (HTTP {status}). Check the input and server policy.", 2)
        else:
            note = " Check account state before retrying." if method != "GET" else ""
            super().__init__(f"Synapse request failed (HTTP {status})." + note, kind="server_error",
                             outcome="unknown" if method != "GET" else "failed")


class Accounts:
    def __init__(self, target, token, server_url=None, sqlite_path=None):
        if token is not None and not BEARER.fullmatch(token):
            raise ManagerError("Invalid Synapse bearer token format.", 2)
        self.target = target
        self.token = token
        self.domain = target.metadata["server_name"]
        url = server_url or target.metadata["listener_url"]
        if not url:
            raise ManagerError("Supply --server-url when no loopback client listener is configured.", 2)
        self.url = validate_url(url)
        self.in_container = server_url is None
        self.actor = None
        self.sqlite_path = sqlite_path

    def call(self, method, path, *, query=None, body=None, authenticated=True):
        if query:
            path += "?" + urlencode(query)
        request = {
            "url": self.url, "method": method, "path": path,
            "token": self.token if authenticated else None, "body": body,
        }

        def send():
            response = self.target.worker("http", request=request) if self.in_container else host_read(request)
            return _http_reply(response)

        try:
            response = send()
            delay = response.get("retry_after_ms")
            if method == "GET" and response["status"] == 429 and type(delay) is int and 0 <= delay <= 1500:
                time.sleep(delay / 1000)
                response = send()
        except ManagerError as error:
            if method != "GET" and error.kind in UNCERTAIN_TRANSPORT_ERRORS:
                error.outcome = "unknown"
            raise
        status, result = response["status"], response["body"]
        if not 200 <= status < 300:
            raise APIError(status, result.get("errcode"), method, response.get("retry_after_ms"))
        return result

    def verify_admin(self):
        identity = self.call("GET", "/_matrix/client/v3/account/whoami")
        user = identity.get("user_id")
        if (not isinstance(user, str) or not user.startswith("@")
                or user.partition(":")[2] != self.domain or identity.get("is_guest")):
            raise ManagerError("The token identity does not match the selected Synapse server.", 6)
        if self.target.metadata["mas"]:
            self.call("GET", USER_API, query={"limit": 1, "guests": "false"})
        else:
            result = self.call("GET", "/_synapse/admin/v1/users/" + quote(user, safe="") + "/admin")
            if result.get("admin") is not True:
                raise ManagerError("The token belongs to a non-administrator account.", 6)
        self.actor = user

    def require_mutation_target(self):
        if not self.in_container:
            raise ManagerError("--server-url supports read operations. Use the selected container's listener for account changes.", 2)
        if getattr(self.target, "shared_network", False):
            raise ManagerError("Account changes require a Synapse container with its own network namespace.", 2)

    def verify_active_admin(self):
        self.verify_admin()
        profile = self._profile(self.actor)
        if any(profile.get(key) for key in ("deactivated", "locked", "suspended")):
            raise ManagerError("Use an active, unrestricted administrator for account changes.", 6)

    def user_id(self, entered, *, create=False):
        value = entered.strip().removeprefix("@")
        localpart, separator, domain = value.partition(":")
        pattern = CREATABLE if create else LEGACY_LOCALPART
        full = f"@{localpart}:{self.domain}"
        if (not pattern.fullmatch(localpart) or len(full) > 255
                or (separator and domain != self.domain)):
            raise ManagerError("Use a valid local Matrix user ID on the selected server.", 2)
        return full

    def path(self, user_id):
        return USER_API + "/" + quote(user_id, safe="")

    def _profile(self, user_id):
        result = self.call("GET", self.path(user_id))
        if result.get("name") != user_id:
            raise ManagerError("Synapse returned an unexpected account identity.")
        return result

    def _verify_state(self, user_id, field, expected):
        try:
            profile = self._profile(user_id)
        except ManagerError:
            raise ManagerError("Synapse accepted the change. Final state could not be verified.", 7) from None
        if profile.get(field) != expected:
            raise ManagerError("Synapse accepted the change. The account does not show the expected state.", 7)

    def room_memberships(self, user_id):
        escaped = quote(user_id, safe="")
        try:
            membership = self.call("GET", "/_synapse/admin/v1/users/" + escaped + "/memberships")
            rooms = membership.get("memberships")
        except APIError as error:
            if error.status != 404:
                raise
            joined = self.call("GET", "/_synapse/admin/v1/users/" + escaped + "/joined_rooms").get("joined_rooms")
            if not isinstance(joined, list) or not all(isinstance(room, str) for room in joined):
                raise ManagerError("Synapse returned invalid joined room data.") from None
            rooms = dict.fromkeys(joined, "join")
        if not isinstance(rooms, dict):
            raise ManagerError("Synapse returned invalid membership data.")
        return rooms

    def info(self, entered, *, include_private=False):
        user_id = self.user_id(entered)
        profile = self._profile(user_id)
        escaped = quote(user_id, safe="")
        devices = self.call("GET", "/_synapse/admin/v2/users/" + escaped + "/devices").get("devices")
        if not isinstance(devices, list):
            raise ManagerError("Synapse returned invalid device data.")
        if not all(isinstance(device, dict) for device in devices):
            raise ManagerError("Synapse returned invalid device data.")
        if not include_private:
            public_profile = {"name", "displayname", "avatar_url", "admin", "deactivated", "locked",
                              "suspended", "creation_ts", "user_type", "is_guest", "erased", "approved"}
            public_device = {"device_id", "display_name", "last_seen_ts", "user_id"}
            profile = {key: value for key, value in profile.items() if key in public_profile}
            devices = [{key: value for key, value in item.items() if key in public_device} for item in devices]
        return {"account": profile, "devices": devices, "memberships": self.room_memberships(user_id)}

    def list_page(self, *, size=25, cursor=None, search=None, state="all"):
        if not 1 <= size <= 100:
            raise ManagerError("Page size must be from 1 to 100.", 2)
        query = {
            "limit": size,
            "deactivated": "true" if state in {"all", "deactivated", "locked"} else "false",
            "locked": "true" if state in {"all", "deactivated", "locked"} else "false",
        }
        if self.target.metadata["mas"]:
            query["guests"] = "false"
        if search:
            query["name"] = search
        if cursor is not None:
            query["from"] = cursor
        page = self.call("GET", USER_API, query=query)
        rows = page.get("users")
        if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
            raise ManagerError("Synapse returned an invalid list of users.")
        next_token = page.get("next_token")
        if next_token is not None and not re.fullmatch(r"[0-9]{1,18}", str(next_token)):
            raise ManagerError("Synapse returned an invalid pagination cursor.")
        if state in {"deactivated", "locked"}:
            rows = [row for row in rows if row.get(state)]
        return {"users": rows, "next_token": next_token, "server_total": page.get("total")}

    def require_local_passwords(self):
        if self.target.metadata["mas"]:
            raise ManagerError("Use the Matrix Authentication Service admin tools for this account operation.", 2)
        if not self.target.metadata["local_passwords"]:
            raise ManagerError("This server uses external authentication for passwords.", 2)

    def create(self, entered, password, admin=False):
        self.require_mutation_target()
        self.require_local_passwords()
        user_id = self.user_id(entered, create=True)
        localpart = user_id[1:].partition(":")[0]
        try:
            response = _http_reply(self.target.worker(
                "register", url=self.url, localpart=localpart, password=password, admin=admin,
            ))
        except ManagerError as error:
            if error.kind in UNCERTAIN_TRANSPORT_ERRORS:
                error.outcome = "unknown"
            raise
        status, result = response["status"], response["body"]
        if not 200 <= status < 300:
            raise APIError(status, result.get("errcode"), "POST")
        if result.get("user_id") != user_id:
            raise ManagerError("Registration returned an unexpected identity. Check the target account.", 7)
        if self.actor:
            self._verify_state(user_id, "admin", admin)
        return {"action": "create", "user_id": user_id, "admin": admin}

    def change(self, action, entered, *, password=None, external_auth=False):
        self.require_mutation_target()
        user_id = self.user_id(entered)
        if user_id == self.actor and action in {"deactivate", "lock", "suspend", "reset-password"}:
            raise ManagerError("Use another administrator for that operation on your own account.", 2)
        if self.target.metadata["mas"]:
            raise ManagerError("Use the Matrix Authentication Service admin tools for account changes.", 2)
        if external_auth and (action != "reactivate" or not self.target.metadata.get("external_login")):
            raise ManagerError("External reactivation requires a configured external login provider.", 2)
        if action in {"reset-password", "reactivate"} and not external_auth:
            self.require_local_passwords()
            if not password:
                raise ManagerError("This account needs a new password.", 2)
        profile = self._profile(user_id)
        if action == "reactivate" and not profile.get("deactivated"):
            raise ManagerError("The account is already active. Use reset-password to change its password.", 2)
        escaped = quote(user_id, safe="")
        if action == "reset-password":
            self.call("POST", "/_synapse/admin/v1/reset_password/" + escaped, body={
                "new_password": password, "logout_devices": True,
            })
        elif action == "deactivate":
            self.call("POST", "/_synapse/admin/v1/deactivate/" + escaped, body={"erase": False})
        elif action == "reactivate":
            self.target.worker("reactivation_readiness", sqlite_path=self.sqlite_path)
            if not self._profile(user_id).get("deactivated"):
                raise ManagerError("The account became active while waiting. Check its current state.", 2)
            body = {"deactivated": False}
            if password:
                body["password"] = password
            self.call("PUT", self.path(user_id), body=body)
        elif action in {"lock", "unlock"}:
            self.call("PUT", self.path(user_id), body={"locked": action == "lock"})
        elif action in {"suspend", "unsuspend"}:
            self.call("PUT", "/_synapse/admin/v1/suspend/" + escaped, body={"suspend": action == "suspend"})
        else:
            raise ManagerError("Unknown account operation.", 2)
        if action in STATES:
            self._verify_state(user_id, *STATES[action])
        result = {"action": action, "user_id": user_id}
        if action == "deactivate":
            try:
                rooms = self.room_memberships(user_id)
                result["room_departures"] = "pending" if "join" in rooms.values() else "complete"
            except ManagerError:
                result["room_departures"] = "unknown"
        return result
