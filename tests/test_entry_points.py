import http.client
import json
import subprocess
import sys
from threading import Thread

from app.access import Actor
from app.domain.contracts import DEMOS, PROFILE
from app.http_api import create_server
from tests.support import CatalogCase, VIEWER, nonempty_example

VIEW_TOKEN = "fixture-viewer-is-local-only-001"
EDIT_TOKEN = "fixture-editor-is-local-only-002"
PUBLISH_TOKEN = "fixture-publisher-is-local-only-003"


class HttpTests(CatalogCase):
    def setUp(self):
        super().setUp()
        tokens = {VIEW_TOKEN: VIEWER, EDIT_TOKEN: Actor("http-editor", "editor"),
                  PUBLISH_TOKEN: Actor("http-publisher", "publisher")}
        self.server = create_server(("127.0.0.1", 0), self.catalog, tokens)
        self.thread = Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        self.thread.start()
        self.addCleanup(self.close_server)
        self.generation = self.seed()

    def close_server(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(2)

    def request(self, verb, path, token=None, body=None, extra=None):
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        if body is not None:
            headers["Content-Type"] = "application/json"
        headers.update(extra or {})
        client = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=3)
        try:
            client.request(verb, path, json.dumps(body) if body is not None else None, headers)
            response = client.getresponse()
            return response.status, dict(response.getheaders()), json.loads(response.read())
        finally:
            client.close()

    def test_health_is_public_profile_is_protected(self):
        self.assertEqual(self.request("GET", "/healthz")[2]["status"], "ok")
        status, headers, _ = self.request("GET", "/v1/profile")
        self.assertEqual((status, headers["WWW-Authenticate"]), (401, "Bearer"))
        self.assertEqual(self.request("GET", "/v1/profile", VIEW_TOKEN)[2]["title"], PROFILE["title"])

    def test_auth_role_gates_edit_and_audit(self):
        state = {"expected_generation": self.generation, "revision": 1}
        for token in (VIEW_TOKEN, EDIT_TOKEN):
            self.assertEqual(self.request("POST", "/v1/publish", token, state)[0], 403)
            self.assertEqual(self.request("GET", "/v1/audit", token)[0], 403)
        self.assertEqual(self.request("GET", "/v1/audit", PUBLISH_TOKEN)[0], 200)

    def test_live_query_and_structured_validation(self):
        query, expected = nonempty_example()
        status, headers, result = self.request("POST", "/v1/search", VIEW_TOKEN, {"query": query, "observe": True})
        self.assertEqual(status, 200)
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertEqual(result["items"][0]["id"], expected)
        self.assertEqual(len(result["impression_id"]), 32)
        status, _, body = self.request("POST", "/v1/search", VIEW_TOKEN, {"query": []})
        self.assertEqual(status, 400)
        self.assertIn("error", body)

    def test_invalid_content_type_and_duplicate_url_parameter(self):
        status, _, _ = self.request("POST", "/v1/search", VIEW_TOKEN, {"query": {}}, {"Content-Type": "text/plain"})
        self.assertEqual(status, 400)
        status, _, _ = self.request("GET", "/v1/audit?after=1&after=2", PUBLISH_TOKEN)
        self.assertEqual(status, 400)

    def test_handover_claim_retry_and_effectiveness_endpoints(self):
        consultations = [{"id": "old-c1", "sequence": 1, "variant": "old", "delivered": True},
                         {"id": "new-c1", "sequence": 1, "variant": "new", "delivered": True}]
        receipts = [{"id": "old-r1", "sequence": 1, "consultation_id": "old-c1", "citation_id": "cite-a"},
                    {"id": "old-r1b", "sequence": 1, "consultation_id": "old-c1", "citation_id": "cite-b"}]
        status, _, intake = self.request("POST", "/v1/consultations", EDIT_TOKEN,
                                         {"events": consultations}, {"Idempotency-Key": "hc"})
        self.assertEqual(status, 200)
        self.assertEqual(intake["accepted"], ["old-c1", "new-c1"])
        status, _, _ = self.request("POST", "/v1/adoption-receipts", EDIT_TOKEN,
                                    {"events": receipts}, {"Idempotency-Key": "hr"})
        self.assertEqual(status, 200)
        # viewer 不能登记，但可以查成效、领交接单。
        self.assertEqual(self.request("POST", "/v1/consultations", VIEW_TOKEN,
                                      {"events": consultations}, {"Idempotency-Key": "denied"})[0], 403)
        status, _, reading = self.request("GET", "/v1/effectiveness", VIEW_TOKEN)
        self.assertEqual(status, 200)
        self.assertEqual(reading["variants"]["old"]["adoption_receipts"], 2)
        status, _, first = self.request("POST", "/v1/handover-claims", VIEW_TOKEN, {"handover_no": "H-HTTP"})
        self.assertEqual(status, 200)
        # 断线重试（同号重领）读回原单。
        status, _, retry = self.request("POST", "/v1/handover-claims", VIEW_TOKEN, {"handover_no": "H-HTTP"})
        self.assertEqual(status, 200)
        self.assertEqual(retry, first)
        status, _, reopened = self.request("GET", "/v1/handovers?handover_no=H-HTTP", VIEW_TOKEN)
        self.assertEqual(status, 200)
        self.assertEqual(reopened["handover_no"], "H-HTTP")
        status, _, detail = self.request("GET", "/v1/receipts?consultation_id=old-c1", VIEW_TOKEN)
        self.assertEqual(status, 200)
        self.assertEqual(detail["receipt_count"], 2)
        self.assertEqual(self.request("GET", "/v1/handovers?handover_no=missing", VIEW_TOKEN)[0], 404)


class CliTests(CatalogCase):
    def run_cli(self, *args, input_json=None):
        return subprocess.run([sys.executable, "-m", "app", "--db", str(self.database), *args],
                              input=json.dumps(input_json) if input_json is not None else None,
                              capture_output=True, text=True, timeout=10)

    def test_cli_demo_seeds_and_returns_structured_case_results(self):
        result = self.run_cli("demo")
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(report["passed"], len(DEMOS))
        self.assertEqual(len(report["examples"]), len(DEMOS))
        self.assertEqual(json.loads(self.run_cli("seed").stdout)["created"], False)

    def test_cli_reads_stdin_and_returns_json_errors(self):
        self.seed()
        query, expected = nonempty_example()
        result = self.run_cli("--role", "viewer", "--actor", VIEWER.name, "search", "-", input_json=query)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["items"][0]["id"], expected)
        denied = self.run_cli("--role", "viewer", "audit")
        self.assertEqual(denied.returncode, 2)
        self.assertIn("error", json.loads(denied.stderr))

    def test_cli_handover_flow(self):
        consultations = {"events": [
            {"id": "old-c1", "sequence": 1, "variant": "old", "delivered": True},
            {"id": "new-c1", "sequence": 1, "variant": "new", "delivered": True}]}
        result = self.run_cli("consultations", "-", "--key", "cli-c", input_json=consultations)
        self.assertEqual(result.returncode, 0, result.stderr)
        receipts = {"events": [
            {"id": "old-r1", "sequence": 1, "consultation_id": "old-c1", "citation_id": "cite-a"},
            {"id": "old-r1b", "sequence": 1, "consultation_id": "old-c1", "citation_id": "cite-b"}]}
        result = self.run_cli("receipts", "-", "--key", "cli-r", input_json=receipts)
        self.assertEqual(result.returncode, 0, result.stderr)
        result = self.run_cli("--role", "viewer", "effectiveness")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["variants"]["old"]["adoption_receipts"], 2)
        result = self.run_cli("--role", "viewer", "handover", "-",
                              input_json={"handover_no": "CLI-H"})
        self.assertEqual(result.returncode, 0, result.stderr)
        ticket = json.loads(result.stdout)
        self.assertEqual(ticket["handover_no"], "CLI-H")
        # 重领读回同一快照。
        again = self.run_cli("--role", "viewer", "handover", "-",
                             input_json={"handover_no": "CLI-H"})
        self.assertEqual(json.loads(again.stdout), ticket)
