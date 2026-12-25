from datetime import datetime, timezone
from decimal import Decimal
from http.client import IncompleteRead
from io import BytesIO
import json
from pathlib import Path
import tempfile
from unittest import TestCase, mock
from urllib.error import HTTPError

from scripts.export_postgres import build_export
from scripts.export_sulu_pool import build_sulu_export
from scripts.merge_wallet_reports import merge_reports
from wallet_quota_pipeline import build_cycle_providers
from walletquota.aggregate import aggregate_results
from walletquota.config import AppSettings
from walletquota.models import Order, ProviderResult
from walletquota.registry import UnavailableProvider
from walletquota.reporting import write_report_bundle


URL = "https://app-api.ukpaycenter.com/app/api/orderOut/searchList"
SESSION = {"appToken": "private-token-fixture", "memberCode": "private-member-fixture"}


def row(key, amount="100.25", status="0", **extra):
    return {"id": key, "orderAmount": amount, "payStatus": status,
            "commissionAmount": "9.01", "commissionAmountAdd": "6", **extra}


def reply(rows):
    return BytesIO(json.dumps({"status": "200", "body": rows}).encode())


class UKPayTests(TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.path = self.root / "session.json"
        self.path.write_text(json.dumps(SESSION))
        self.path.chmod(0o600)
        self.values = {
            "ENABLED_PROVIDERS": "atgpay,ukpay",
            "UKPAY_SESSION_FILE": str(self.path),
            "UKPAY_REQUEST_DELAY_MS": "0",
        }

    def provider(self):
        providers = build_cycle_providers(AppSettings.from_values(self.values), include_hoyo=True)
        self.assertEqual([p.name for p in providers], ["atgpay", "ukpay", "hoyopay"])
        self.assertNotIsInstance(providers[1], UnavailableProvider)
        return providers[1]

    def test_four_tabs_in_one_snapshot_filter_deduplicate_and_export(self):
        provider = self.provider()
        a = row("101", orderAmountRange="1", appToken=SESSION["appToken"])
        b = row(102, "0.50", 0)
        responses = [reply([a, b, row("103", status="10")]), reply([a]),
                     reply([b, row("104", "5000.75")]), reply([])]
        start = datetime.now(timezone.utc)
        with mock.patch("urllib.request.OpenerDirector.open", side_effect=responses) as post:
            result = provider.run()
        self.assertEqual(result.status, "success")
        self.assertEqual(post.call_count, 4)
        for i, call in enumerate(post.call_args_list):
            request = call.args[0]
            self.assertEqual(request.get_method(), "POST")
            self.assertEqual(request.full_url, URL)
            self.assertEqual(json.loads(request.data), {"orderAmountRange": str(i)})
            headers = {k.lower(): v for k, v in request.header_items()}
            self.assertEqual(headers.get("user-agent"), "WalletQuota/ukpay-readonly/1.0")
            for key, value in {**SESSION, "packageName": "com.nh.spro.deal",
                               "version": "4.1.1", "versionCode": "51"}.items():
                self.assertEqual(headers[key.lower()], value)
        self.assertEqual([o.order_id for o in result.orders], ["101", "102", "104"])
        self.assertEqual(result.orders[0].income, Decimal("9.01"))
        self.assertEqual(result.metadata["order_types"], [0, 1, 2, 3])
        self.assertEqual(result.metadata["duplicate_count"], 2)
        self.assertEqual(len(result.metadata["pool_snapshots"]), 4)
        other = ProviderResult.success("atgpay", (Order("atgpay", "101", Decimal("8")),), {})
        aggregate = aggregate_results([other, result], start, datetime.now(timezone.utc))
        self.assertEqual(aggregate.total["order_count"], 4)
        self.assertEqual(aggregate.total["order_amount"], Decimal("5109.50"))
        bundle = write_report_bundle(aggregate, self.root)
        replay = merge_reports([bundle.aggregate_json])
        run_id, local_sql = build_export(replay)
        sulu = build_sulu_export(replay, run_id)
        self.assertIn("E'ukpay', E'UKPAY'", sulu)
        self.assertIn(result.metadata["pool_snapshots"][0]["finished_at"], sulu)
        self.assertIn("E'0,1,2,3', E'success', TRUE, 3, E'5101.50'::numeric", sulu)
        saved = bundle.aggregate_json.read_text() + bundle.channel_csv["ukpay"].read_text()
        for credential in SESSION.values():
            self.assertNotIn(credential, saved + local_sql + sulu)

    def test_empty_only_after_all_four_valid_responses(self):
        provider = self.provider()
        with mock.patch("urllib.request.OpenerDirector.open", side_effect=[reply([]) for _ in range(4)]):
            result = provider.run()
        self.assertTrue(result.complete)
        self.assertFalse(result.orders)
        self.assertTrue(all(s["complete"] for s in result.metadata["pool_snapshots"]))

    def test_failed_tab_retains_other_observations_but_excludes_from_total(self):
        provider = self.provider()
        with mock.patch("urllib.request.OpenerDirector.open", side_effect=[
            reply([row(1)]), reply([]), TimeoutError("private error"),
            TimeoutError("private error"), reply([row(2)]),
        ]):
            result = provider.run()
        self.assertEqual(result.status, "partial")
        self.assertEqual(len(result.orders), 2)
        self.assertFalse(result.metadata["pool_snapshots"][2]["complete"])
        self.assertNotIn("private error", repr(result))
        now = datetime.now(timezone.utc)
        self.assertEqual(aggregate_results([result], now, now).total["order_count"], 0)

    def test_truncated_response_retries_only_that_read_and_never_counts_fragments(self):
        provider = self.provider()
        with mock.patch("urllib.request.OpenerDirector.open", side_effect=[
            reply([row(1)]), IncompleteRead(b'{"body":['), reply([row(1), row(2)]),
            reply([]), reply([]),
        ]) as post:
            result = provider.run()
        self.assertEqual([json.loads(c.args[0].data)["orderAmountRange"] for c in post.call_args_list],
                         ["0", "1", "1", "2", "3"])
        self.assertEqual(result.status, "success")
        self.assertEqual(len(result.orders), 2)
        self.assertEqual(result.metadata["duplicate_count"], 1)
        self.assertEqual(result.metadata["retry_count"], 1)

    def test_conflicting_amount_or_later_unavailable_order_is_not_trusted(self):
        provider = self.provider()
        with mock.patch("urllib.request.OpenerDirector.open", side_effect=[
            reply([row(1), row(2)]), reply([row(1, "101")]), reply([row(2, status="10")]), reply([]),
        ]):
            result = provider.run()
        self.assertEqual(result.status, "partial")
        self.assertNotIn("2", [o.order_id for o in result.orders])
        self.assertEqual(len(result.orders), 1)
        self.assertGreaterEqual(result.metadata["conflicting_order_count"], 1)

    def test_rejected_session_stops_requests_and_reload_uses_new_file(self):
        provider = self.provider()
        with mock.patch("urllib.request.OpenerDirector.open", side_effect=[
            BytesIO(b'{"status":"601","message":"private-token-fixture"}'),
        ]) as post:
            result = provider.run()
        self.assertEqual(post.call_count, 1)
        self.assertEqual(result.status, "error")
        self.assertEqual(result.error.category, "authentication")
        self.assertNotIn(SESSION["appToken"], repr(result))
        self.path.write_text(json.dumps({**SESSION, "appToken": "replacement"}))
        with mock.patch("urllib.request.OpenerDirector.open", side_effect=[reply([]) for _ in range(4)]) as post:
            self.assertTrue(provider.run().complete)
            self.assertEqual(post.call_args.args[0].get_header("Apptoken"), "replacement")

    def test_malformed_and_upgrade_responses_never_report_empty_pool(self):
        provider = self.provider()
        for invalid in (True, None, {}, [{"id": "1"}], [row(1, "NaN")],
                        [row(1, "-1")], [row(1, "bad")], [row("", "1")]):
            with self.subTest(body=invalid), mock.patch(
                "urllib.request.OpenerDirector.open", side_effect=[reply(invalid) for _ in range(4)]
            ):
                self.assertEqual(provider.run().status, "error")

    def test_expired_mid_cycle_keeps_observed_rows_and_does_not_retry(self):
        provider = self.provider()
        with mock.patch("urllib.request.OpenerDirector.open", side_effect=[
            reply([row("123")]), HTTPError(URL, 401, "private", {}, None),
        ]) as post:
            result = provider.run()
        self.assertEqual(post.call_count, 2)
        self.assertEqual(result.status, "partial")
        self.assertEqual(len(result.orders), 1)
        self.assertIn("authentication", result.error.message)

    def test_access_denied_and_mandatory_upgrade_do_not_trigger_login_or_retry(self):
        upgrade = reply([])
        upgrade.headers = {"needUpdateFlag": "2"}
        for response, category in ((HTTPError(URL, 403, "denied", {}, BytesIO()), "access"),
                                   (upgrade, "upgrade")):
            with self.subTest(category=category), mock.patch(
                "urllib.request.OpenerDirector.open", side_effect=[response]
            ) as post:
                result = self.provider().run()
                self.assertEqual(result.status, "error")
                self.assertEqual(result.error.category, category)
                self.assertEqual(post.call_count, 1)

    def test_missing_or_invalid_configuration_does_not_send_a_request(self):
        for changes in ({"UKPAY_SESSION_FILE": str(self.root / "missing")},
                        {"UKPAY_TIMEOUT_SECONDS": "nan"}, {"UKPAY_REQUEST_DELAY_MS": "-1"},
                        {"UKPAY_API_BASE": "https://untrusted.invalid"}):
            with self.subTest(changes=changes), mock.patch("urllib.request.OpenerDirector.open") as post:
                with mock.patch.dict(self.values, changes):
                    result = self.provider().run()
                self.assertEqual(result.error.category, "configuration")
                post.assert_not_called()
        for content in ("{}", "bad", '{"appToken":"bad\\nheader","memberCode":"M"}'):
            with self.subTest(content=content), mock.patch("urllib.request.OpenerDirector.open") as post:
                self.path.write_text(content)
                self.assertEqual(self.provider().run().error.category, "configuration")
                post.assert_not_called()

    def test_redirect_cannot_forward_private_headers(self):
        from urllib.request import HTTPRedirectHandler
        provider = self.provider()
        with mock.patch("urllib.request.OpenerDirector.open", autospec=True,
                        side_effect=lambda *a, **kw: reply([])) as post:
            provider.run()
        opener, request = post.call_args.args[:2]
        redirect = next(handler for handler in opener.handlers if isinstance(handler, HTTPRedirectHandler))
        self.assertIsNone(redirect.redirect_request(
            request, None, 302, "Found", {}, "https://untrusted.invalid"
        ))
