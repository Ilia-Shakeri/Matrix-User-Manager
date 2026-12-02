"""Use the Synapse admin endpoints for all account changes."""

import hashlib
import hmac
import re
from urllib.parse import quote, urlencode

from .runtime import ManagerError, synapse_request, validate_url


USER_API = "/_synapse/admin/v2/users"
REGISTER_API = "/_synapse/admin/v1/register"
CREATABLE = re.compile(r"[a-z0-9._=/+-]+")
LEGACY_LOCALPART = re.compile(r"[\x21-\x39\x3b-\x7e]+")


class APIError(ManagerError):
    def __init__(self, status, code, method):
        self.status = status
        self.code = code
        if code == "M_USER_IN_USE" or status == 409:
            super().__init__("The user already exists.", 5)
        elif status == 404:
            super().__init__("Account or Synapse endpoint not found.", 4)
        elif status in {401, 403}:
            super().__init__("Synapse denied access; check the administrator token and server policy.", 6)
        elif status == 429:
            super().__init__("Synapse rate limited the request; retry later.")
        elif 400 <= status < 500:
            super().__init__(f"Synapse rejected the request (HTTP {status}); check the input and server policy.", 2)
        else:
            note = " Check account state before retrying." if method != "GET" else ""
            super().__init__(f"Synapse request failed (HTTP {status})." + note)


class Accounts:
    def __init__(self, target, token, server_url=None):
        self.target = target
        self.token = token
        self.domain = target.metadata["server_name"]
        url = server_url or target.metadata["listener_url"]
        if not url:
            raise ManagerError("No loopback client listener found; supply --server-url.", 2)
        self.url = validate_url(url)
        self.in_container = server_url is None
        self.actor = None

    def call(self, method, path, *, query=None, body=None, authenticated=True):
        if query:
            path += "?" + urlencode(query)
        request = {
            "url": self.url, "method": method, "path": path,
            "token": self.token if authenticated else None, "body": body,
        }
        if self.in_container:
            response = self.target.docker.worker(self.target.container_id, {"action": "http", "request": request})
        else:
            response = synapse_request(**request)
        status, result = response["status"], response["body"]
        if not 200 <= status < 300:
            raise APIError(status, result.get("errcode"), method)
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

    def info(self, entered):
        user_id = self.user_id(entered)
        profile = self._profile(user_id)
        devices = self.call("GET", "/_synapse/admin/v2/users/" + quote(user_id, safe="") + "/devices")
        try:
            membership = self.call("GET", "/_synapse/admin/v1/users/" + quote(user_id, safe="") + "/memberships")
            rooms = membership["memberships"]
        except APIError as error:
            if error.status != 404:
                raise
            joined = self.call("GET", "/_synapse/admin/v1/users/" + quote(user_id, safe="") + "/joined_rooms")
            rooms = {room_id: "join" for room_id in joined["joined_rooms"]}
        return {"account": profile, "devices": devices["devices"], "memberships": rooms}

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
        if state in {"deactivated", "locked"}:
            rows = [row for row in rows if row.get(state)]
        return {"users": rows, "next_token": page.get("next_token"), "server_total": page.get("total")}

    def require_local_passwords(self):
        if self.target.metadata["mas"]:
            raise ManagerError("Use the Matrix Authentication Service admin tools for this account operation.", 2)
        if not self.target.metadata["local_passwords"]:
            raise ManagerError("This server uses external authentication for passwords.", 2)

    def create(self, entered, password, admin=False):
        self.require_local_passwords()
        user_id = self.user_id(entered, create=True)
        localpart = user_id[1:].partition(":")[0]
        secret = self.target.worker("registration_secret")
        nonce = self.call("GET", REGISTER_API, authenticated=False).get("nonce")
        if not isinstance(nonce, str) or not nonce:
            raise ManagerError("Synapse did not issue a registration nonce.")
        fields = (nonce, localpart, password, "admin" if admin else "notadmin")
        digest = hmac.new(secret.encode(), "\x00".join(fields).encode(), hashlib.sha1).hexdigest()
        result = self.call("POST", REGISTER_API, authenticated=False, body={
            "nonce": nonce, "username": localpart, "password": password, "admin": admin, "mac": digest,
        })
        if result.get("user_id") != user_id:
            raise ManagerError("Registration returned an unexpected identity; check the target account.")
        return {"action": "create", "user_id": user_id, "admin": admin}

    def change(self, action, entered, *, password=None, external_auth=False):
        user_id = self.user_id(entered)
        if user_id == self.actor and action in {"deactivate", "lock", "suspend", "reset-password"}:
            raise ManagerError("Use another administrator for that operation on your own account.", 2)
        if self.target.metadata["mas"]:
            raise ManagerError("Use the Matrix Authentication Service admin tools for account changes.", 2)
        if action in {"reset-password", "reactivate"} and not external_auth:
            self.require_local_passwords()
            if not password:
                raise ManagerError("This account needs a new password.", 2)
        self._profile(user_id)
        escaped = quote(user_id, safe="")
        if action == "reset-password":
            self.call("POST", "/_synapse/admin/v1/reset_password/" + escaped, body={
                "new_password": password, "logout_devices": True,
            })
        elif action == "deactivate":
            self.call("POST", "/_synapse/admin/v1/deactivate/" + escaped, body={"erase": False})
        elif action == "reactivate":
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
        return {"action": action, "user_id": user_id}
