"""Issue and retire the two host-scoped OpenBao Agent identities."""

import re

from .http_json import HttpStatusError
from .inventory import HOST_LABEL
from .validation import require_type

APPROLE_ID = re.compile(r"[A-Za-z0-9_-]{1,256}")
MANAGED_AUTH = "onboardrr-compose"
MANAGED_POLICY = "onboardrr-compose-host"
KOMODO_AUTH = "onboardrr-komodo"
BOOTSTRAP_FIELDS = (
    "role_id", "secret_id", "projects", "docker_api_port", "host_ip", "komodo_role_id",
    "komodo_secret_id", "komodo_common_mount", "komodo_newt_mount", "auth_mount",
    "periphery_cache", "hostname_cache", "legacy_templates", "compose_config_variables",
    "komodo_auth_mount", "komodo_template", "secret_id_accessor", "komodo_secret_id_accessor",
    "retired", "komodo_retired", "retirement_pending",
)


def _identifier(value):
    if not isinstance(value, str) or not APPROLE_ID.fullmatch(value):
        raise ValueError("Check the OpenBao Agent role and SecretID accessor in OpenBao.")
    return value


def _data(response, section="data"):
    data = response.get(section) if isinstance(response, dict) else None
    return require_type(data, dict, "OpenBao returned an invalid AppRole response. Check the dedicated role.")


class AgentRole:
    def __init__(self, bao, device, *, core=False):
        if not HOST_LABEL.fullmatch(device):
            raise ValueError("Use a valid OpenBao Agent host name.")
        self.bao = bao
        self.name = "komodo" if core else "compose"
        self.prefix = "komodo_" if core else ""
        self.mount = KOMODO_AUTH if core else MANAGED_AUTH
        self.policy = "onboardrr-komodo-core" if core else MANAGED_POLICY
        self.role = f"{device}-komodo-core" if core else device
        self.endpoint = f"/v1/auth/{self.mount}/role/{self.role}"

    def request(self, method, suffix, data=None):
        return self.bao.service.request(method, self.endpoint + suffix, headers=self.bao.headers,
                                        operation="OpenBao Agent identity", data=data)

    def role_id(self):
        return _identifier(_data(self.request("GET", "/role-id")).get("role_id"))

    def ensure_role(self):
        try:
            return self.role_id()
        except HttpStatusError as error:
            if error.status != 404:
                raise
        # The two controller ACLs constrain the JSON types of these parameters.
        flag = True if self.mount == KOMODO_AUTH else "true"
        settings = {"bind_secret_id": flag, "token_no_default_policy": flag,
                    "token_policies": self.policy, "token_period": "3600"}
        if self.mount == MANAGED_AUTH:
            settings.update(secret_id_num_uses="0", secret_id_ttl="0", token_num_uses="0")
        self.request("POST", "", settings)
        return self.role_id()

    def verify(self, role_id, secret_id):
        response = self.bao.service.request("POST", f"/v1/auth/{self.mount}/login", headers={},
                                            operation="verify managed Agent identity",
                                            data={"role_id": role_id, "secret_id": secret_id})
        auth = _data(response, "auth")
        token = auth.get("client_token")
        if not isinstance(token, str) or not token:
            raise ValueError("OpenBao did not return an Agent verification token.")
        self.bao.service.request("POST", "/v1/auth/token/revoke-self", headers={"X-Vault-Token": token},
                                 operation="revoke bootstrap verification token", data={})
        metadata = auth.get("metadata")
        if (auth.get("policies") != [self.policy] or not isinstance(metadata, dict)
                or metadata.get("role_name") != self.role):
            raise ValueError("The managed OpenBao AppRole does not have the expected host policy.")

    def destroy(self, accessor):
        self.request("POST", "/secret-id-accessor/destroy", {"secret_id_accessor": accessor})

    def provision(self, path, record, *, version=None):
        prefix = self.prefix
        role_id = self.ensure_role()
        issued = _data(self.request("POST", "/secret-id", {}))
        accessor = _identifier(issued.get("secret_id_accessor"))
        rollback = True
        try:
            secret_id = _identifier(issued.get("secret_id"))
            self.verify(role_id, secret_id)
            fields = {prefix + "role_id": role_id, prefix + "secret_id": secret_id,
                      prefix + "auth_mount": self.mount, prefix + "secret_id_accessor": accessor}
            if record.get(prefix + "retired"):
                fields[prefix + "retired"] = False
            updated = {**record, **fields}
            # A lost response can follow a committed KV write. From here on, only
            # revoke when the rejected write or a competing CAS winner is known.
            rollback = False
            try:
                if version is None:
                    self.bao.create(path, updated)
                else:
                    self.bao.patch(path, fields, version=version)
            except (ValueError, OSError) as error:
                rejected = isinstance(error, HttpStatusError) and 400 <= error.status < 500 and error.status != 408
                rollback = rejected
                if rejected and error.status not in (400, 409):
                    raise
                try:
                    current, revision = self.bao.fields_with_version(path, *BOOTSTRAP_FIELDS)
                except (ValueError, OSError) as failure:
                    if rejected:
                        raise error from failure
                    raise ValueError("Cannot confirm the Agent identity write. Review the dedicated AppRole "
                                     "and bootstrap record before retrying.") from failure
                if current.get(prefix + "secret_id") == secret_id:
                    rollback = False
                    if any(current.get(key) != value for key, value in fields.items()):
                        raise ValueError("Review the changed OpenBao Agent bootstrap identity.")
                    return current
                if revision > (version or 0):
                    rollback = True
                    if version is None and not current.get("retirement_pending"):
                        return current
                if not rollback:
                    raise ValueError("OpenBao did not confirm the Agent identity write. Check the dedicated "
                                     "AppRole and bootstrap record before retrying.") from error
                raise
            return updated
        finally:
            if rollback:
                self.destroy(accessor)

    def lookup(self, secret_id):
        try:
            result = self.request("POST", "/secret-id/lookup", {"secret_id": secret_id})
        except HttpStatusError as error:
            if error.status != 404:
                raise
            return None
        return _identifier(_data(result).get("secret_id_accessor")) if result is not None else None


def retire_identities(bao, device, *, apply):
    roles = [AgentRole(bao, device), AgentRole(bao, device, core=True)]
    path = f"deployments/compose-agent/{device}"
    result = {"device": device, "agents": [], "status": "absent"}
    try:
        record, version = bao.fields_with_version(path, *BOOTSTRAP_FIELDS)
    except HttpStatusError as error:
        if error.status != 404:
            raise
        return result

    # Inspect both identities before changing either. A managed mount alone is
    # insufficient evidence when operators rotate a SecretID outside Onboardrr.
    pending = record.get("retirement_pending") is True
    targets = []
    for role in roles:
        prefix = role.prefix
        if not any(prefix + field in record for field in ("role_id", "secret_id", "secret_id_accessor")):
            continue
        if record.get(prefix + "retired") is True and prefix + "secret_id" not in record:
            continue
        if record.get(prefix + "auth_mount") != role.mount or role.role_id() != record.get(prefix + "role_id"):
            raise ValueError("Refusing to retire an unmanaged or changed OpenBao Agent role.")
        secret_id = _identifier(record.get(prefix + "secret_id"))
        saved = record.get(prefix + "secret_id_accessor")
        if pending:
            _identifier(saved)
        actual = role.lookup(secret_id)
        if actual is None and not pending:
            raise ValueError("Cannot verify the current OpenBao Agent SecretID.")
        if actual is not None and saved is not None and actual != saved:
            raise ValueError("The OpenBao Agent SecretID accessor changed. Review the host record.")
        targets.append((role, secret_id, actual))
        result["agents"].append(role.name)
    if not targets:
        return result
    if not apply:
        return {**result, "status": "preview"}

    # Persist a CAS-protected intent to allow retries after partial revocation,
    # including credentials enrolled before accessors were saved in KV.
    if not pending:
        intent = {"retirement_pending": True, **{
            role.prefix + "secret_id_accessor": accessor for role, _, accessor in targets
        }}
        bao.patch(path, intent, version=version)
        record.update(intent)
    current, version = bao.fields_with_version(path, *BOOTSTRAP_FIELDS)
    if current != record:
        raise ValueError("OpenBao Agent bootstrap changed. Preview retirement again.")
    changes = {"retirement_pending": None}
    for role, secret_id, accessor in targets:
        if accessor is not None:
            role.destroy(accessor)
            if role.lookup(secret_id) is not None:
                raise ValueError("OpenBao did not confirm Agent SecretID revocation. Retry retirement.")
        changes.update({role.prefix + "secret_id": None, role.prefix + "secret_id_accessor": None,
                        role.prefix + "retired": True})
    bao.patch(path, changes, version=version)
    saved, _ = bao.fields_with_version(path, *BOOTSTRAP_FIELDS)
    if any(saved.get(key) != value for key, value in changes.items()):
        raise ValueError("OpenBao did not confirm Agent retirement. Check the host record.")
    return {**result, "status": "retired"}
