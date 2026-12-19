from unittest import mock

from django.core.cache import cache
from django.test import override_settings
from rest_framework.test import APITestCase
from rest_framework.throttling import ScopedRateThrottle
from rest_framework_tracking.models import APIRequestLog

REPORTS_URL = "/api/alpha/reports/"
SECRET = "site-proxy-secret"
CONTRIBUTOR_IP = "203.0.113.7"
SITE_IP = "198.51.100.1"


@override_settings(SITE_PROXY_SECRET=SECRET)
class SiteProxyClientIPTest(APITestCase):
    def setUp(self):
        # ScopedRateThrottle counts through the default cache: start from scratch.
        cache.clear()

    def post_report(self, **headers):
        # Empty body: the throttle and the call log run before the validation.
        return self.client.post(
            REPORTS_URL, {}, format="json", REMOTE_ADDR=SITE_IP, **headers
        )

    def logged_ip(self) -> str:
        return APIRequestLog.objects.get().remote_addr

    def test_right_secret_gives_the_contributor_ip(self):
        """
        Input: a call from the site IP with the right secret and the contributor IP.
        Expected: the call log holds the contributor IP.
        """
        self.post_report(
            HTTP_X_SITE_PROXY_SECRET=SECRET, HTTP_X_SITE_CLIENT_IP=CONTRIBUTOR_IP
        )

        self.assertEqual(self.logged_ip(), CONTRIBUTOR_IP)

    @mock.patch.dict(ScopedRateThrottle.THROTTLE_RATES, {"create_report": "1/min"})
    def test_throttle_counts_each_contributor(self):
        """
        Input: report rate 1/min; two reports relayed for contributor A, then one
        for contributor B, all from the site IP.
        Expected: A's first passes the throttle (400), A's second gets 429, B's
        passes (400).
        """
        relay = {"HTTP_X_SITE_PROXY_SECRET": SECRET}

        first = self.post_report(**relay, HTTP_X_SITE_CLIENT_IP=CONTRIBUTOR_IP)
        second = self.post_report(**relay, HTTP_X_SITE_CLIENT_IP=CONTRIBUTOR_IP)
        other = self.post_report(**relay, HTTP_X_SITE_CLIENT_IP="2001:db8::1")

        self.assertEqual(
            [first.status_code, second.status_code, other.status_code],
            [400, 429, 400],
        )

    def test_header_ignored_without_the_right_secret(self):
        """
        Input: the contributor IP sent with a wrong secret, then with no secret.
        Expected: both calls are logged with the IP of the caller.
        """
        self.post_report(
            HTTP_X_SITE_PROXY_SECRET="wrong", HTTP_X_SITE_CLIENT_IP=CONTRIBUTOR_IP
        )
        self.post_report(HTTP_X_SITE_CLIENT_IP=CONTRIBUTOR_IP)

        self.assertEqual(
            list(APIRequestLog.objects.values_list("remote_addr", flat=True)),
            [SITE_IP, SITE_IP],
        )

    @override_settings(SITE_PROXY_SECRET=None)
    def test_header_ignored_when_no_secret_is_set(self):
        """
        Input: no secret in the settings; a call sends an empty secret and the
        contributor IP.
        Expected: logged with the IP of the caller.
        """
        self.post_report(
            HTTP_X_SITE_PROXY_SECRET="", HTTP_X_SITE_CLIENT_IP=CONTRIBUTOR_IP
        )

        self.assertEqual(self.logged_ip(), SITE_IP)

    def test_malformed_ip_is_ignored(self):
        """
        Input: right secret, X-Site-Client-IP "1.2.3.4, 5.6.7.8".
        Expected: logged with the IP of the caller.
        """
        self.post_report(
            HTTP_X_SITE_PROXY_SECRET=SECRET, HTTP_X_SITE_CLIENT_IP="1.2.3.4, 5.6.7.8"
        )

        self.assertEqual(self.logged_ip(), SITE_IP)
