import json
import unittest
from unittest.mock import Mock, patch

from fastapi.testclient import TestClient
from requests.exceptions import Timeout

from douyin_translate_app.app import app, _tiktok_error, tiktok_account
from douyin_translate_app.tiktok_client import TikTokAPIError, _json_response, active_tokens
from douyin_translate_app.tiktok_store import TikTokConfig


class TikTokConnectionRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.config = TikTokConfig("test-key", "test-secret", "https://example.com/callback", "video.publish")

    @patch("douyin_translate_app.tiktok_client.load_tokens", return_value={})
    def test_missing_tokens_are_reconnect_not_gateway_failure(self, _):
        with self.assertRaises(TikTokAPIError) as raised:
            active_tokens(self.config)
        response = _tiktok_error(raised.exception)
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.detail["action"], "reconnect_tiktok")

    def test_expired_token_and_scope_have_reconnect_action(self):
        for code in ("access_token_invalid", "scope_not_authorized"):
            with self.subTest(code=code):
                response = Mock(status_code=401)
                response.json.return_value = {"error": {"code": code, "message": "Please reconnect"}}
                with self.assertRaises(TikTokAPIError) as raised:
                    _json_response(response, "读取账号")
                self.assertEqual(_tiktok_error(raised.exception).status_code, 409)

    def test_oauth_invalid_grant_has_reconnect_action(self):
        response = Mock(status_code=400)
        response.json.return_value = {"error": "invalid_grant", "error_description": "expired"}
        with self.assertRaises(TikTokAPIError) as raised:
            _json_response(response, "刷新令牌")
        self.assertEqual(raised.exception.action, "reconnect_tiktok")

    @patch("douyin_translate_app.tiktok_client.clear_tokens")
    @patch("douyin_translate_app.tiktok_client._refresh_access_token", side_effect=Timeout("network"))
    @patch("douyin_translate_app.tiktok_client.load_tokens")
    def test_network_error_does_not_clear_saved_tokens(self, load, refresh, clear):
        load.return_value = {"access_token": "test", "refresh_token": "test", "expires_at": 1}
        with self.assertRaises(Timeout):
            active_tokens(self.config)
        clear.assert_not_called()

    def test_network_error_hides_sensitive_raw_exception(self):
        failure = _tiktok_error(Timeout("https://secret:password@proxy/?token=PRIVATE"))
        self.assertEqual(failure.status_code, 503)
        self.assertNotIn("PRIVATE", json.dumps(failure.detail))
        self.assertNotIn("password", json.dumps(failure.detail))

    def test_rate_limit_remains_distinct(self):
        failure = _tiktok_error(TikTokAPIError("rate limit", code="rate_limit_exceeded"))
        self.assertEqual(failure.status_code, 429)

    def test_real_creator_route_returns_actionable_json(self):
        with patch("douyin_translate_app.app._admin_credentials", return_value=("admin", "test-password")), \
             patch("douyin_translate_app.app._tiktok_config", return_value=self.config), \
             patch("douyin_translate_app.tiktok_client.load_tokens", return_value={}), \
             patch("douyin_translate_app.app.query_creator_info") as query:
            response = TestClient(app).post("/api/tiktok/creator-info", auth=("admin", "test-password"))
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["detail"]["action"], "reconnect_tiktok")
        self.assertNotIn("www-authenticate", response.headers)
        query.assert_not_called()

    def test_creator_route_network_error_is_not_internal_server_error(self):
        with patch("douyin_translate_app.app._admin_credentials", return_value=("admin", "test-password")), \
             patch("douyin_translate_app.app._tiktok_config", return_value=self.config), \
             patch("douyin_translate_app.app.active_tokens", return_value={"access_token":"test"}), \
             patch("douyin_translate_app.app.query_creator_info", side_effect=Timeout("network")):
            response = TestClient(app).post("/api/tiktok/creator-info", auth=("admin", "test-password"))
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json()["detail"]["code"], "tiktok_network_error")

    def test_account_network_problem_is_reported_without_disconnecting(self):
        with patch("douyin_translate_app.app.TikTokConfig.load", return_value=self.config), \
             patch("douyin_translate_app.app.load_tokens", return_value={"access_token":"test"}), \
             patch("douyin_translate_app.app.active_tokens", side_effect=Timeout("network")):
            result = tiktok_account()
        self.assertTrue(result["connected"])
        self.assertIn("TikTok", result["connection_error"])

    def test_account_invalid_access_token_offers_reconnect(self):
        with patch("douyin_translate_app.app.TikTokConfig.load", return_value=self.config), \
             patch("douyin_translate_app.app.load_tokens", return_value={"access_token":"test"}), \
             patch("douyin_translate_app.app.active_tokens", side_effect=TikTokAPIError("expired", action="reconnect_tiktok")):
            result = tiktok_account()
        self.assertFalse(result["connected"])
        self.assertTrue(result["needs_reconnect"])

    def test_valid_creator_response_is_preserved(self):
        response = Mock(status_code=200)
        response.json.return_value = {"error":{"code":"ok"}, "data":{"privacy_level_options":["SELF_ONLY"]}}
        self.assertEqual(_json_response(response, "读取账号")["data"]["privacy_level_options"], ["SELF_ONLY"])


if __name__ == "__main__":
    unittest.main()
