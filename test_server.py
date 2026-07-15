import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

try:
    from sendy_mcp import server
except ImportError:  # Supports running tests directly from a standalone clone.
    import server


class SendyBatchOpsTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.env = patch.dict(os.environ, {
            "SENDY_API_KEY": "test-key",
            "SENDY_BASE_URL": "https://sendy.example.com",
            "SENDY_BRAND_ID": "1",
            "SENDY_LIST_MAP_FILE": str(Path(self.temp.name) / "lists.json"),
            "SENDY_CAMPAIGN_LEDGER_FILE": str(Path(self.temp.name) / "campaigns.json"),
        }, clear=False)
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.temp.cleanup()

    def test_new_list_captures_ui_id_and_is_idempotent(self):
        response = Mock(status_code=302, headers={"Location": "/subscribers?i=16&l=321"})
        with patch.object(
            server,
            "_lists",
            side_effect=[[], [{"name": "Test batch", "id": "encrypted"}], [{"name": "Test batch", "id": "encrypted"}]],
        ), patch.object(server, "_session_request", return_value=response):
            created = server.sendy_create_dedicated_list("16", "Test batch", True)
            existing = server.sendy_create_dedicated_list("16", "Test batch", True)
        self.assertEqual(created["ui_list_id"], "321")
        self.assertEqual(created["state"], "created")
        self.assertEqual(existing["state"], "existing")
        self.assertEqual(existing["ui_list_id"], "321")

    def test_custom_fields_reuse_persisted_state_without_ui_scrape(self):
        server._update_list_state("16", "Test batch", ui_list_id="321", fields=[])
        response = Mock(status_code=302, headers={"Location": "/custom-fields?i=16&l=321"}, text="")
        with patch.object(server, "_session_request", return_value=response) as request:
            result = server._ensure_fields("16", "Test batch", ["store_name", "source"])
        self.assertTrue(result["verified"])
        self.assertEqual(result["created"], ["store_name", "source"])
        self.assertEqual(request.call_count, 4)  # initial/final GET attempts plus two POSTs

    def test_import_maps_all_nine_personalization_fields(self):
        row = {"email": "shop@example.com", **{name: f"value-{name}" for name in server.STANDARD_FIELDS}}
        with patch.object(server, "_subscription_status", return_value="Not subscribed"), \
             patch.object(server, "_api_post", return_value="1") as api_post, \
             patch.object(server, "_verify", return_value={"verified": True}) as verify:
            result = server.sendy_import_batch("list-id", [row], True)
        payload = api_post.call_args.args[1]
        self.assertTrue(result["verified"])
        for name in server.STANDARD_FIELDS:
            self.assertEqual(payload[name], f"value-{name}")
        verify.assert_called_once_with("list-id", ["shop@example.com"])

    def test_campaign_ledger_is_not_accepted_without_live_proof(self):
        server._record_campaign("16", "Campaign A", {"title": "Campaign A", "status": "Scheduled"})
        page = Mock(text="<html><body>No matching campaign</body></html>")
        with patch.object(server, "_session_request", return_value=page):
            self.assertIsNone(server._campaign_row("16", "Campaign A"))

    def test_campaign_live_row_supplements_but_does_not_trust_ledger(self):
        server._record_campaign("16", "Campaign A", {"title": "Campaign A", "status": "Scheduled"})
        page = Mock(text="<html><body><table><tr><td>Campaign A Scheduled</td></tr></table></body></html>")
        with patch.object(server, "_session_request", return_value=page):
            result = server._campaign_row("16", "Campaign A")
        self.assertEqual(result["status"], "Scheduled")
        self.assertEqual(result["source"], "live-sendy-page")

    def test_campaign_exact_live_list_and_schedule_proof(self):
        app = Mock(text='''<html><body><table><tr id="592"><td><span>Scheduled</span>
            <a href="send-to?i=16&amp;c=592" title="Scheduled on Thu, Jul 16, 2099 01:05PM (America/New_York)">Campaign A</a>
            </td></tr></table></body></html>''')
        send_to = Mock(text='''<html><body>
            <select id="email_list" name="email_list[]"><option value="208" data-quantity="50" selected>Test batch</option></select>
            <select id="email_list_exclude" name="email_list_exclude[]"></select>
            </body></html>''')
        with patch.object(server, "_session_request", side_effect=[app, send_to]), \
             patch.object(server, "_lists", return_value=[{"name": "Test batch", "id": "encrypted"}]), \
             patch.object(server, "_ui_list_id", return_value="208"):
            result = server._campaign_row("16", "Campaign A", "encrypted", "Jul 16 2099 1:05PM")
        self.assertTrue(result["verified"])
        self.assertEqual(result["campaign_id"], "592")
        self.assertEqual(result["recipient_lists"][0]["value"], "208")

    def test_logged_out_detects_javascript_redirect(self):
        response = Mock(url="https://sendy.example/app?i=16", headers={}, text='window.location = "https://sendy.example/login?redirect=app?i=16";')
        self.assertTrue(server._looks_logged_out(response))

    def test_cookie_domain_comes_from_configured_base_url(self):
        self.assertEqual(server._sendy_hostname(), "sendy.example.com")

    def test_health_defaults_to_configured_brand(self):
        response = Mock(url="https://sendy.example.com/list?i=1", headers={}, text="<html></html>")
        with patch.object(server, "_load_session_cookies", return_value="none"), \
             patch.object(server, "_lists", return_value=[]), \
             patch.object(server, "_session_request", return_value=response):
            result = server.sendy_health()
        self.assertEqual(list(result["brands"]), ["1"])

    def test_past_schedule_is_refused(self):
        with self.assertRaisesRegex(ValueError, "future time"):
            server._parse_future_schedule("2020-01-01 12:00", "America/New_York")


if __name__ == "__main__":
    unittest.main()
