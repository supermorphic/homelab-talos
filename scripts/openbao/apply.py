"""Attended application of reviewed objects, followed by independent API reads."""

import copy
from pathlib import Path

from . import guards
from .configuration import Difference, ObjectSpec, SafeError, canonical_json, load_document
from .drift import CONNECTION_DETAILS, compare, sanitize
from .verify import INVENTORY_ENDPOINTS, _keys

DESIRED = guards.PACKAGE / "config/desired.json"
SENSITIVE = {"service_account_jwt", "token_reviewer_jwt", "password", "client_secret", "jwt"}
RETIRED_ROLES = {"diagnostic": "debugger", "publisher": "report-publisher"}
AUDIT = {
    "type": "file",
    "description": "Homelab hashed audit output",
    "options": {"file_path": "stdout", "log_raw": "false", "hmac_accessor": "true"},
    "local": False,
}


def _safe_source(document):
    for spec in document["objects"]:
        prefixes = {
            "auth-method": "sys/auth/",
            "secret-mount": "sys/mounts/",
            "jwt-config": "auth/",
            "jwt-role": "auth/homelab-jwt/role/",
            "approle-role": "auth/homelab-approle/role/",
            "userpass-user": "auth/homelab-userpass/users/",
            "policy": "sys/policies/acl/",
            "kubernetes-config": "",
            "issuance-role": "kubernetes/roles/",
            "database-connection": "automation-data/config/",
            "database-role": "automation-data/roles/",
            "token-role": "auth/token/roles/",
        }
        expected = prefixes[spec.kind] + spec.name
        if spec.kind in {"jwt-config", "kubernetes-config"}:
            expected += "/config"
        if spec.path != expected or SENSITIVE & set(spec.fields):
            raise SafeError("invalid-source")


def retirement_specs(document):
    roles = {s.name: s for s in document["objects"] if s.kind == "issuance-role"}
    return [
        ObjectSpec("issuance-role", old, "kubernetes/roles/" + old, roles[current].fields)
        for old, current in RETIRED_ROLES.items()
        if old not in document["inventories"]["issuance-role"] and current in roles
    ]


def unreviewed_connection_settings(actual):
    """Stored connection settings outside the reviewed set, which a write cannot remove."""
    details = actual.get("connection_details") if isinstance(actual, dict) else None
    return set(details) - CONNECTION_DETAILS if isinstance(details, dict) else set()


def snapshot(desired_path, client, *, retiring=False, connection_repair=False):
    document = load_document(desired_path)
    _safe_source(document)
    retired = retirement_specs(document) if retiring else []
    inventory = {}
    for kind, endpoint in INVENTORY_ENDPOINTS.items():
        # Role endpoints do not exist until their parent backend is mounted.
        parent = {
            "jwt-role": ("auth-method", "homelab-jwt/"),
            "approle-role": ("auth-method", "homelab-approle/"),
            "userpass-user": ("auth-method", "homelab-userpass/"),
            "issuance-role": ("secret-mount", "kubernetes/"),
            "database-connection": ("secret-mount", "automation-data/"),
            "database-role": ("secret-mount", "automation-data/"),
        }.get(kind)
        if parent and parent[1] not in inventory[parent[0]]:
            inventory[kind] = {"keys": []}
            continue
        response = client.request(
            "GET" if kind in {"auth-method", "secret-mount"} else "LIST", endpoint
        )
        actual = _keys(response, kind)
        allowed = set(document["inventories"][kind]) | set(
            document["builtin_exceptions"].get(kind, [])
        )
        if kind == "issuance-role":
            allowed |= {s.name for s in retired}
        if actual - allowed:
            raise SafeError("invalid-response")
        inventory[kind] = response
    states = {}
    for spec in document["objects"]:
        if spec.kind in {"auth-method", "secret-mount"}:
            actual = inventory[spec.kind].get(spec.name)
        elif (
            spec.kind in inventory
            and spec.name not in _keys(inventory[spec.kind], spec.kind)
            or spec.kind == "jwt-config"
            and "homelab-jwt/" not in inventory["auth-method"]
            or spec.kind == "kubernetes-config"
            and "kubernetes/" not in inventory["secret-mount"]
        ):
            actual = None
        else:
            actual = client.request("GET", spec.path)
        # Some upstream APIs return documented empty credential fields.
        if isinstance(actual, dict) and any(
            actual.get(field) not in ("", None) for field in SENSITIVE & set(actual)
        ):
            raise SafeError("invalid-response")
        differences = compare(spec, actual)
        extra = (
            unreviewed_connection_settings(actual) if spec.kind == "database-connection" else set()
        )
        if connection_repair and extra and not extra & SENSITIVE:
            # Only the issuer reset passes connection_repair: it recreates the connection,
            # so the reviewed settings must still read cleanly without the extra ones.
            details = {k: v for k, v in actual["connection_details"].items() if k not in extra}
            differences = [
                *compare(spec, {**actual, "connection_details": details}),
                Difference(spec.kind, spec.name, "connection_details", "changed"),
            ]
        if any(d.state in {"unexpected", "inaccessible"} for d in differences):
            raise SafeError("invalid-response")
        if (
            spec.kind in {"auth-method", "secret-mount"}
            and actual is not None
            and (
                actual.get("type") != spec.fields["type"]
                or any(
                    actual.get(key, False) != spec.fields.get(key, False)
                    for key in ("local", "seal_wrap")
                )
            )
        ):
            raise SafeError("invalid-response")
        states[(spec.kind, spec.name)] = (actual, differences)
    for spec in retired:
        actual = (
            client.request("GET", spec.path)
            if spec.name in _keys(inventory["issuance-role"], "issuance-role")
            else None
        )
        if actual is not None and compare(spec, actual):
            raise SafeError("source-mismatch")
        states[(spec.kind, spec.name)] = (actual, [])
    return document, states


def _issuer_reset_required(spec, states):
    """Only the issuer reset can create a connection, because that needs its password."""
    return spec.kind == "database-connection" and states[(spec.kind, spec.name)][0] is None


def _changes(document, states):
    writes = [
        {
            "kind": s.kind,
            "name": s.name,
            "action": "issuer-reset" if _issuer_reset_required(s, states) else "write",
        }
        for s in document["objects"]
        if states[(s.kind, s.name)][1]
    ]
    return writes + [
        {"kind": s.kind, "name": s.name, "action": "delete"}
        for s in retirement_specs(document)
        if (s.kind, s.name) in states and states[(s.kind, s.name)][0] is not None
    ]


def _write(spec, actual, client, token, password=None):
    payload = copy.deepcopy(spec.fields)
    path = spec.path.rstrip("/")
    if spec.kind == "approle-role" and actual is not None:
        if actual.get("local_secret_ids", False) != payload.get("local_secret_ids", False):
            raise SafeError("invalid-source")
        payload.pop("local_secret_ids", None)
    if spec.kind == "policy":
        payload["policy"] = canonical_json(payload["policy"]).decode()
    if spec.kind == "userpass-user" and password is not None:
        payload["password"] = password
    if spec.kind in {"auth-method", "secret-mount"} and actual is not None:
        path += "/tune"
        payload = {**payload["config"], "description": payload["description"]}
    if spec.kind == "database-connection":
        if actual is None and password is None:
            raise SafeError("issuer-reset-required")
        # Connection settings are written flat. Without a password, OpenBao keeps the
        # stored one; only the issuer reset supplies it.
        payload = {**payload.pop("connection_details"), **payload}
        # OpenBao reads root_credentials_rotate_statements but writes
        # root_rotation_statements. Under the read name, the write would store the
        # value as an unreviewed connection setting that later writes cannot remove.
        if "root_credentials_rotate_statements" in payload:
            payload["root_rotation_statements"] = payload.pop("root_credentials_rotate_statements")
        if password is not None:
            payload["password"] = password
    client.post(path, payload, token=token)


def verify_configuration(desired_path, client, *, allow_issuer_reset=False):
    document, states = snapshot(desired_path, client)
    pending = [
        f"{s.kind}/{s.name}" for s in document["objects"] if _issuer_reset_required(s, states)
    ]
    differences = [
        d
        for (kind, name), (_, findings) in states.items()
        if not (allow_issuer_reset and f"{kind}/{name}" in pending)
        for d in findings
    ]
    sanitized = sanitize(differences, source=desired_path)
    if sanitized["differences"]:
        only_pending = {f"{d['kind']}/{d.get('name')}" for d in sanitized["differences"]}
        raise SafeError(
            "issuer-reset-required"
            if pending and only_pending <= set(pending)
            else "source-mismatch"
        )
    if allow_issuer_reset and pending:
        sanitized["issuer_reset_required"] = pending
    return sanitized


def audit_state(client):
    value = client.request("GET", "sys/audit")
    if not isinstance(value, dict) or set(value) - {"homelab/"}:
        raise SafeError("invalid-response")
    current = value.get("homelab/")
    if current is None:
        return False
    if (
        not isinstance(current, dict)
        or current.get("type") != AUDIT["type"]
        or current.get("options") != AUDIT["options"]
        or current.get("local", False) is not False
    ):
        raise SafeError("source-mismatch")
    return True


def require_audit(client):
    """Audit devices are owned by server configuration, never by an API write."""
    if not audit_state(client):
        raise SafeError("audit-unavailable")


def install_initial(client, token, password, kubeconfig, expected_target, desired_path=DESIRED):
    if hasattr(client, "set_token"):
        client.set_token(token)
    require_audit(client)
    document, states = snapshot(desired_path, client)
    for spec in document["objects"]:
        actual, differences = states[(spec.kind, spec.name)]
        if differences and not _issuer_reset_required(spec, states):
            guards.assert_mutation_allowed(kubeconfig)
            if guards.freeze_target(kubeconfig, "initialize") != expected_target:
                raise SafeError("source-mismatch")
            _write(spec, actual, client, token, password if spec.kind == "userpass-user" else None)
    guards.assert_mutation_allowed(kubeconfig)
    if guards.freeze_target(kubeconfig, "initialize") != expected_target:
        raise SafeError("source-mismatch")
    require_audit(client)
    verify_configuration(desired_path, client, allow_issuer_reset=True)


def run(
    *,
    desired_path: Path = DESIRED,
    client,
    token: str,
    kubeconfig: Path,
    confirm: str = "",
    journal: list,
    operator_password: str | None = None,
):
    target = guards.freeze_target(kubeconfig, "config-apply")
    require_audit(client)
    document, states = snapshot(desired_path, client, retiring=True)
    changes = _changes(document, states)
    audit = audit_state(client)
    plan_digest = guards.digest(
        {
            "target": target,
            "changes": changes,
            "before": {f"{k}/{n}": a for (k, n), (a, _) in states.items()},
        }
    )
    required = guards.confirmation("config-apply", target["source_revision"], plan_digest)
    if confirm != required:
        return {"status": "confirmation-required", "confirmation": required, "changes": changes}
    guards.assert_mutation_allowed(kubeconfig)
    if guards.freeze_target(kubeconfig, "config-apply") != target:
        raise SafeError("source-mismatch")
    _, repeated = snapshot(desired_path, client, retiring=True)
    if repeated != states or audit_state(client) != audit:
        raise SafeError("source-mismatch")
    missing_operator = states[("userpass-user", "openbao-operator")][0] is None
    if missing_operator and (not isinstance(operator_password, str) or not operator_password):
        raise SafeError("authentication-failed")
    for spec in document["objects"]:
        actual, differences = states[(spec.kind, spec.name)]
        if differences and not _issuer_reset_required(spec, states):
            guards.assert_mutation_allowed(kubeconfig)
            if guards.freeze_target(kubeconfig, "config-apply") != target:
                raise SafeError("source-mismatch")
            _write(
                spec,
                actual,
                client,
                token,
                operator_password if spec.kind == "userpass-user" and actual is None else None,
            )
            journal.append("configuration-written")
    for spec in retirement_specs(document):
        actual = states[(spec.kind, spec.name)][0]
        if actual is None:
            continue
        if client.request("GET", spec.path) != actual:
            raise SafeError("source-mismatch")
        guards.assert_mutation_allowed(kubeconfig)
        if guards.freeze_target(kubeconfig, "config-apply") != target:
            raise SafeError("source-mismatch")
        client.delete(spec.path, token=token)
        journal.append("legacy-issuance-role-retired")
    guards.assert_mutation_allowed(kubeconfig)
    if guards.freeze_target(kubeconfig, "config-apply") != target:
        raise SafeError("source-mismatch")
    require_audit(client)
    result = verify_configuration(desired_path, client, allow_issuer_reset=True)
    if result.get("issuer_reset_required"):
        return {"status": "issuer-reset-required", **result}
    return {"status": "pass", **result}
