import copy
import json
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts.openbao import apply
from scripts.openbao.configuration import SafeError, load_document

DESIRED = Path("kubernetes/apps/security/openbao/config/desired.json")


class StateClient:
    """API boundary fake with separately retained live state and write history."""

    def __init__(self):
        self.document = load_document(DESIRED)
        self.responses = json.loads(
            (Path(__file__).parent / "fixtures/openbao-2.7-read-responses.json").read_text()
        )
        self.responses.update(
            json.loads(
                (
                    Path(__file__).parent / "fixtures/openbao-scoped-profile-responses.json"
                ).read_text()
            )["responses"]
        )
        self.readbacks = {}
        for spec in self.document["objects"]:
            if spec.kind in {"auth-method", "secret-mount"}:
                endpoint = "sys/auth" if spec.kind == "auth-method" else "sys/mounts"
                response = self.responses["GET " + endpoint][spec.name]
            else:
                response = self.responses["GET " + spec.path]
            self.readbacks[(spec.kind, spec.name)] = response
        self.state = copy.deepcopy(self.readbacks)
        # Complete pinned-2.7 pathConfigRead response, independently specified in a fixture.
        self.jwt_readback = json.loads(
            (Path(__file__).parent / "fixtures/openbao-2.7-jwt-config.json").read_text()
        )["data"]
        self.state[("jwt-config", "homelab-jwt")] = copy.deepcopy(self.jwt_readback)
        self.writes = []
        self.payloads = []
        self.ignore_writes = False
        self.deletes = []
        self.ignore_deletes = False
        self.audit = {
            "homelab/": {
                "type": "file",
                "options": {"file_path": "stdout", "log_raw": "false", "hmac_accessor": "true"},
                "local": False,
            }
        }

    def request(self, method, path):
        if path == "sys/audit":
            return copy.deepcopy(self.audit)
        from scripts.openbao.verify import INVENTORY_ENDPOINTS

        for kind, endpoint in INVENTORY_ENDPOINTS.items():
            if endpoint != path:
                continue
            names = {name for k, name in self.state if k == kind}
            builtin = self.document["builtin_exceptions"].get(kind, [])
            if method == "GET":
                return {
                    **{name: self.state[(kind, name)] for name in names},
                    **{name: {} for name in builtin},
                }
            return {"keys": sorted(names | set(builtin))}
        for spec in self.document["objects"]:
            if path == spec.path:
                return copy.deepcopy(self.state.get((spec.kind, spec.name)))
        if path.startswith("kubernetes/roles/"):
            return copy.deepcopy(self.state.get(("issuance-role", path.rsplit("/", 1)[1])))
        raise AssertionError(path)

    def post(self, path, payload, token=None):
        self.writes.append(path)
        self.payloads.append((path, copy.deepcopy(payload)))
        if not self.ignore_writes:
            for spec in self.document["objects"]:
                if path == spec.path.rstrip("/") and spec.kind == "database-connection":
                    # Pinned 2.7.0 behavior, observed on a dev server: the write schema
                    # fields stay top-level, and every other key, including a read-only
                    # field name, is merged into connection_details and kept by later
                    # writes. The password is stored but never read back.
                    current = self.state.get((spec.kind, spec.name))
                    state = (
                        copy.deepcopy(current)
                        if current
                        else {
                            # A created connection reads back only what was written.
                            "plugin_version": "",
                            "connection_details": {},
                        }
                    )
                    flat = dict(payload)
                    self.password_received = flat.pop("password", None)
                    if "root_rotation_statements" in flat:
                        state["root_credentials_rotate_statements"] = flat.pop(
                            "root_rotation_statements"
                        )
                    schema = {
                        "plugin_name",
                        "plugin_version",
                        "verify_connection",
                        "allowed_roles",
                        "password_policy",
                    }
                    state.update({k: flat.pop(k) for k in list(flat) if k in schema})
                    state.pop("verify_connection", None)
                    state["connection_details"].update(flat)
                    self.state[(spec.kind, spec.name)] = state
                elif path == spec.path.rstrip("/"):
                    self.state[(spec.kind, spec.name)] = {
                        **copy.deepcopy(self.readbacks[(spec.kind, spec.name)]),
                        **payload,
                    }
                    if spec.kind == "jwt-config":
                        self.state[(spec.kind, spec.name)] = {
                            **copy.deepcopy(self.jwt_readback),
                            **payload,
                        }
                    self.password_received = self.state[(spec.kind, spec.name)].pop(
                        "password", None
                    )
        return {"data": {"claimed": "success"}}

    def delete(self, path, token=None):
        self.deletes.append(path)
        if not self.ignore_deletes:
            if path.startswith("automation-data/config/"):
                self.state.pop(("database-connection", path.rsplit("/", 1)[1]), None)
            else:
                self.state.pop(("issuance-role", path.rsplit("/", 1)[1]), None)
        return {}


class ApplyTest(unittest.TestCase):
    def legacy_roles(self):
        for name in ("diagnostic", "publisher"):
            self.client.state[("issuance-role", name)] = copy.deepcopy(
                self.client.responses["GET kubernetes/roles/" + name]
            )

    def test_retirement_plans_only_owned_roles_and_verifies_absence(self):
        self.legacy_roles()
        plan = apply.run(confirm="", **self.inputs)
        self.assertEqual(self.client.deletes, [])
        self.assertEqual(
            plan["changes"],
            [
                {"kind": "issuance-role", "name": "diagnostic", "action": "delete"},
                {"kind": "issuance-role", "name": "publisher", "action": "delete"},
            ],
        )
        result = apply.run(confirm=plan["confirmation"], **self.inputs)
        self.assertEqual(result["status"], "pass")
        self.assertEqual(
            self.client.deletes, ["kubernetes/roles/diagnostic", "kubernetes/roles/publisher"]
        )
        self.assertNotIn(("issuance-role", "diagnostic"), self.client.state)
        self.assertIn(("issuance-role", "debugger"), self.client.state)
        self.assertEqual(apply.run(confirm="", **self.inputs)["changes"], [])

    def test_retirement_cannot_accept_ignored_delete_or_changed_role(self):
        self.legacy_roles()
        plan = apply.run(confirm="", **self.inputs)
        self.client.ignore_deletes = True
        with self.assertRaises(SafeError):
            apply.run(confirm=plan["confirmation"], **self.inputs)
        self.client.ignore_deletes = False
        self.client.state[("issuance-role", "diagnostic")]["service_account_name"] = "foreign"
        self.client.deletes.clear()
        with self.assertRaises(SafeError):
            apply.run(confirm="", **self.inputs)
        self.assertEqual(self.client.deletes, [])

    def test_retirement_rechecks_role_immediately_before_deletion(self):
        self.legacy_roles()
        plan = apply.run(confirm="", **self.inputs)
        original = self.client.request
        reads = 0

        def request(method, path):
            nonlocal reads
            if path == "kubernetes/roles/diagnostic":
                reads += 1
                if reads == 3:
                    self.client.state[("issuance-role", "diagnostic")]["token_max_ttl"] = 900
            return original(method, path)

        self.client.request = request
        with self.assertRaisesRegex(SafeError, "source-mismatch"):
            apply.run(confirm=plan["confirmation"], **self.inputs)
        self.assertEqual(self.client.deletes, [])

    def test_retirement_rejects_unknown_inventory_and_never_retries_delete(self):
        from scripts.openbao.client import AmbiguousWrite

        self.legacy_roles()
        self.client.state[("issuance-role", "unowned")] = {}
        with self.assertRaises(SafeError):
            apply.run(confirm="", **self.inputs)
        self.assertEqual(self.client.writes + self.client.deletes, [])
        del self.client.state[("issuance-role", "unowned")]
        plan = apply.run(confirm="", **self.inputs)

        def ambiguous(path, token=None):
            self.client.deletes.append(path)
            raise AmbiguousWrite()

        self.client.delete = ambiguous
        with self.assertRaises(AmbiguousWrite):
            apply.run(confirm=plan["confirmation"], **self.inputs)
        self.assertEqual(self.client.deletes, ["kubernetes/roles/diagnostic"])

    def test_observational_configuration_rejects_unretired_roles(self):
        self.legacy_roles()
        with self.assertRaises(SafeError):
            apply.verify_configuration(DESIRED, self.client)
        self.assertEqual(self.client.writes + self.client.deletes, [])

    def setUp(self):
        self.client = StateClient()
        self.target = {"source_revision": "a" * 40, "namespace_uid": "synthetic-ns"}
        self.inputs = {
            "desired_path": DESIRED,
            "client": self.client,
            "token": "synthetic-token",
            "kubeconfig": Path("/synthetic"),
            "journal": [],
        }
        self.patches = [
            patch("scripts.openbao.guards.freeze_target", return_value=self.target),
            patch("scripts.openbao.guards.assert_mutation_allowed"),
        ]
        for p in self.patches:
            p.start()
            self.addCleanup(p.stop)

    def test_plan_confirmation_binds_revision_and_exact_changes(self):
        self.client.state[("issuance-role", "openbao-acceptance")]["token_max_ttl"] = 900
        plan = apply.run(confirm="", **self.inputs)
        self.assertEqual(plan["status"], "confirmation-required")
        self.assertEqual(self.client.writes, [])
        self.assertEqual(
            plan["changes"],
            [{"kind": "issuance-role", "name": "openbao-acceptance", "action": "write"}],
        )
        result = apply.run(confirm=plan["confirmation"], **self.inputs)
        self.assertEqual(result["status"], "pass")
        self.assertEqual(
            self.client.state[("issuance-role", "openbao-acceptance")]["token_max_ttl"], 600
        )

    def test_independent_readback_detects_acknowledged_but_ignored_write(self):
        self.client.state[("issuance-role", "openbao-acceptance")]["token_max_ttl"] = 900
        self.client.ignore_writes = True
        plan = apply.run(confirm="", **self.inputs)
        with self.assertRaises(SafeError):
            apply.run(confirm=plan["confirmation"], **self.inputs)

    def test_missing_operator_requires_explicit_password_and_preserves_it_on_later_apply(self):
        del self.client.state[("userpass-user", "openbao-operator")]
        plan = apply.run(confirm="", **self.inputs)
        with self.assertRaises(SafeError):
            apply.run(confirm=plan["confirmation"], **self.inputs)
        self.assertEqual(self.client.writes, [])
        result = apply.run(
            confirm=plan["confirmation"],
            operator_password="synthetic-retained-password",
            **self.inputs,
        )
        self.assertEqual(result["status"], "pass")
        self.assertNotIn("synthetic-retained-password", str(result))
        self.assertEqual(self.client.password_received, "synthetic-retained-password")
        self.assertEqual(
            self.client.state[("userpass-user", "openbao-operator")]["policies"],
            ["openbao-operator"],
        )
        self.client.password_received = None
        self.client.state[("userpass-user", "openbao-operator")]["token_max_ttl"] = 7200
        plan = apply.run(confirm="", **self.inputs)
        result = apply.run(confirm=plan["confirmation"], **self.inputs)
        self.assertEqual(result["status"], "pass")
        self.assertIsNone(self.client.password_received)

    def test_missing_database_connection_is_left_for_the_issuer_reset(self):
        del self.client.state[("database-connection", "automation-data")]
        plan = apply.run(confirm="", **self.inputs)
        self.assertEqual(
            plan["changes"],
            [{"kind": "database-connection", "name": "automation-data", "action": "issuer-reset"}],
        )
        result = apply.run(confirm=plan["confirmation"], **self.inputs)
        self.assertEqual(self.client.writes, [])
        self.assertEqual(result["status"], "issuer-reset-required")
        self.assertEqual(result["issuer_reset_required"], ["database-connection/automation-data"])
        # Strict callers name the missing step instead of a generic mismatch.
        with self.assertRaisesRegex(SafeError, "issuer-reset-required"):
            apply.verify_configuration(DESIRED, self.client)
        self.client.state[("database-role", "career-ops-read")]["max_ttl"] = 3600
        with self.assertRaisesRegex(SafeError, "source-mismatch"):
            apply.verify_configuration(DESIRED, self.client)

    def test_missing_token_role_is_written_to_the_token_mount(self):
        key = ("token-role", "db-career-ops-read-agent-workstation")
        del self.client.state[key]
        plan = apply.run(confirm="", **self.inputs)
        self.assertEqual(
            plan["changes"],
            [{"kind": "token-role", "name": key[1], "action": "write"}],
        )
        result = apply.run(confirm=plan["confirmation"], **self.inputs)
        self.assertEqual(result["status"], "pass")
        [(path, payload)] = self.client.payloads
        self.assertEqual(path, "auth/token/roles/db-career-ops-read-agent-workstation")
        self.assertEqual(payload["allowed_entity_aliases"], ["agent-workstation"])
        self.assertEqual(payload["allowed_policies"], ["db-career-ops-read"])

    def test_database_connection_update_is_flat_and_keeps_the_stored_password(self):
        self.client.state[("database-connection", "automation-data")]["allowed_roles"] = ["other"]
        plan = apply.run(confirm="", **self.inputs)
        self.assertEqual(
            plan["changes"],
            [{"kind": "database-connection", "name": "automation-data", "action": "write"}],
        )
        result = apply.run(confirm=plan["confirmation"], **self.inputs)
        self.assertEqual(result["status"], "pass")
        [(path, payload)] = self.client.payloads
        self.assertEqual(path, "automation-data/config/automation-data")
        self.assertEqual(
            sorted(payload),
            [
                "allowed_roles",
                "connection_url",
                "password_authentication",
                "password_policy",
                "plugin_name",
                "root_rotation_statements",
                "username",
                "username_template",
            ],
        )
        self.assertEqual(payload["allowed_roles"], ["career-ops-read"])
        self.assertIsNone(self.client.password_received)

    def test_database_connection_write_without_password_refuses_creation(self):
        spec = next(
            s for s in load_document(DESIRED)["objects"] if s.kind == "database-connection"
        )
        with self.assertRaisesRegex(SafeError, "issuer-reset-required"):
            apply._write(spec, None, self.client, "synthetic-token")
        self.assertEqual(self.client.writes, [])

    def test_database_reads_with_a_password_or_unreviewed_setting_are_refused(self):
        for field, value in (("password", "synthetic-leak"), ("max_open_connections", "4")):
            with self.subTest(field=field):
                client = StateClient()
                client.state[("database-connection", "automation-data")]["connection_details"][
                    field
                ] = value
                with self.assertRaisesRegex(SafeError, "invalid-response"):
                    apply.snapshot(DESIRED, client)

    def test_missing_or_raw_audit_cannot_pass_independent_readback(self):
        self.client.audit = {}
        with self.assertRaises(SafeError):
            apply.require_audit(self.client)
        self.assertEqual(self.client.writes, [])
        self.client.audit = {
            "homelab/": {
                "type": "file",
                "options": {"file_path": "stdout", "log_raw": "true", "hmac_accessor": "true"},
            }
        }
        with self.assertRaises(SafeError):
            apply.require_audit(self.client)

    def test_missing_declarative_audit_blocks_configuration_before_any_write(self):
        self.client.audit = {}
        self.client.state[("issuance-role", "openbao-acceptance")]["token_max_ttl"] = 900
        with self.assertRaisesRegex(SafeError, "audit-unavailable"):
            apply.run(confirm="", **self.inputs)
        self.assertEqual(self.client.writes, [])

    def test_unowned_objects_wrong_backend_and_sensitive_fields_refuse(self):
        for key, fields in [
            (("policy", "unowned"), {"policy": {}}),
            (("auth-method", "homelab-jwt/"), {"type": "userpass"}),
            (("kubernetes-config", "kubernetes"), {"service_account_jwt": "synthetic-private"}),
        ]:
            self.setUp()
            self.client.state[key] = fields
            with self.subTest(key=key), self.assertRaises(SafeError):
                apply.run(confirm="", **self.inputs)
            self.assertEqual(self.client.writes, [])


class ApplyBoundaryTest(unittest.TestCase):
    def test_existing_approle_omits_creation_only_control(self):
        from unittest.mock import Mock

        client = Mock()
        spec = next(o for o in load_document(DESIRED)["objects"] if o.kind == "approle-role")
        apply._write(spec, spec.fields, client, "synthetic-token")
        self.assertNotIn("local_secret_ids", client.post.call_args.args[1])

    def test_mount_creation_uses_pinned_server_write_path(self):
        from unittest.mock import Mock

        client = Mock()
        for spec in load_document(DESIRED)["objects"]:
            if spec.kind in {"auth-method", "secret-mount"}:
                apply._write(spec, None, client, "synthetic-token")
                self.assertEqual(client.post.call_args.args[0], spec.path.rstrip("/"))
                apply._write(spec, spec.fields, client, "synthetic-token")
                self.assertEqual(client.post.call_args.args[0], spec.path + "tune")

    def test_source_endpoint_cannot_redirect_owned_write_to_arbitrary_api(self):
        import dataclasses

        document = load_document(DESIRED)
        document["objects"] = (dataclasses.replace(document["objects"][0], path="sys/init"),)
        with self.assertRaises(SafeError):
            apply._safe_source(document)

    def test_changed_plan_requires_fresh_confirmation(self):
        client = StateClient()
        client.state[("issuance-role", "openbao-acceptance")]["token_max_ttl"] = 900
        target = {"source_revision": "a" * 40, "namespace_uid": "synthetic-ns"}
        with patch("scripts.openbao.guards.freeze_target", return_value=target):
            plan = apply.run(
                client=client, token="synthetic", kubeconfig=Path("/synthetic"), journal=[]
            )
            client.state[("issuance-role", "openbao-acceptance")]["token_max_ttl"] = 1200
            result = apply.run(
                client=client,
                token="synthetic",
                kubeconfig=Path("/synthetic"),
                confirm=plan["confirmation"],
                journal=[],
            )
        self.assertEqual(result["status"], "confirmation-required")
        self.assertEqual(client.writes, [])

    def test_root_transport_404_is_distinct_from_denied_read(self):
        import urllib.error

        from scripts.openbao.client import BaoClient, NotFound, ReadFailure

        for code, error in ((404, NotFound), (403, ReadFailure)):
            with self.subTest(code=code):

                def opener(*args, code=code, **kwargs):
                    raise urllib.error.HTTPError(
                        "https://openbao.example", code, "synthetic", {}, None
                    )

                with self.assertRaises(error):
                    BaoClient("https://openbao.example", opener=opener).read("sys/auth")


if __name__ == "__main__":
    unittest.main()
