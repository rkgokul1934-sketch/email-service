"""Unit tests for Phase 4 EmailVerificationService."""
import json
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import dns.exception
import dns.resolver

from app.services.email_verification_service import EmailVerificationService


class TestEmailVerificationService(unittest.IsolatedAsyncioTestCase):
    async def test_invalid_syntax_rejected(self):
        for bad in ["", "not-an-email", "a..b@example.com", "user@localhost", "user name@example.com"]:
            res = await EmailVerificationService.verify_email(bad, policy={})
            self.assertFalse(res["valid"], f"Expected invalid for {bad}")
            self.assertEqual(res["reason"], "invalid_syntax")

    async def test_disposable_domain_rejected(self):
        res = await EmailVerificationService.verify_email("lead@mailinator.com", policy={})
        self.assertFalse(res["valid"])
        self.assertEqual(res["reason"], "disposable_domain")
        self.assertTrue(res["is_disposable"])

    async def test_noreply_rejected_and_role_configurable(self):
        res_noreply = await EmailVerificationService.verify_email("no-reply@acme.com", policy={})
        self.assertFalse(res_noreply["valid"])
        self.assertEqual(res_noreply["reason"], "noreply_address")

        # Role address allowed by default when MX exists
        with patch.object(
            EmailVerificationService,
            "_lookup_mx_sync",
            return_value={"has_mx": True, "mx_hosts": ["mx.acme.com"], "dns_error": False},
        ):
            res_default = await EmailVerificationService.verify_email("sales@acme.com", policy={})
            self.assertTrue(res_default["valid"])
            self.assertTrue(res_default["is_role"])

            res_strict = await EmailVerificationService.verify_email(
                "sales@acme.com",
                policy={"deliverability_guardrails": {"block_role_emails": True}},
            )
            self.assertFalse(res_strict["valid"])
            self.assertEqual(res_strict["reason"], "role_address")

    async def test_mx_nxdomain_rejected_and_redis_cache_used(self):
        mock_redis = AsyncMock()
        mock_redis.get.return_value = None

        with patch.object(
            EmailVerificationService,
            "_lookup_mx_sync",
            return_value={"has_mx": False, "mx_hosts": [], "dns_error": False},
        ):
            res = await EmailVerificationService.verify_email(
                "alice@dead-domain-xyz.com",
                policy={},
                redis_client=mock_redis,
            )

        self.assertFalse(res["valid"])
        self.assertEqual(res["reason"], "no_mx_record")
        mock_redis.setex.assert_called_once()

        # Second call hits Redis cache without DNS lookup
        mock_redis.get.return_value = json.dumps({"has_mx": True, "mx_hosts": ["mx1.good.com"]})
        with patch.object(EmailVerificationService, "_lookup_mx_sync") as mock_dns:
            res_cached = await EmailVerificationService.verify_email(
                "bob@good.com",
                policy={},
                redis_client=mock_redis,
            )
        mock_dns.assert_not_called()
        self.assertTrue(res_cached["valid"])
        self.assertTrue(res_cached["cached"])
        self.assertEqual(res_cached["mx_hosts"], ["mx1.good.com"])

    def test_lookup_mx_sync_timeout_fails_open_nxdomain_fails_closed(self):
        mock_resolver_timeout = MagicMock()
        mock_resolver_timeout.resolve.side_effect = dns.exception.Timeout()
        with patch("app.services.email_verification_service._new_resolver", return_value=mock_resolver_timeout):
            out = EmailVerificationService._lookup_mx_sync("slow-domain.com")
        self.assertTrue(out["has_mx"])
        self.assertTrue(out["dns_error"])

        mock_resolver_nx = MagicMock()
        mock_resolver_nx.resolve.side_effect = dns.resolver.NXDOMAIN()
        with patch("app.services.email_verification_service._new_resolver", return_value=mock_resolver_nx):
            out_nx = EmailVerificationService._lookup_mx_sync("missing-domain.invalid")
        self.assertFalse(out_nx["has_mx"])
        self.assertFalse(out_nx["dns_error"])

    def test_lookup_mx_sync_rfc7505_null_mx_rejects_without_a_fallback(self):
        null_mx_rr = MagicMock()
        null_mx_rr.exchange = "."
        mock_resolver = MagicMock()

        def resolve_side_effect(domain, rtype):
            if rtype == "MX":
                return [null_mx_rr]
            raise AssertionError(f"Should not fall back to {rtype} lookup when Null MX exists")

        mock_resolver.resolve.side_effect = resolve_side_effect
        with patch("app.services.email_verification_service._new_resolver", return_value=mock_resolver):
            out = EmailVerificationService._lookup_mx_sync("gmail.cm")
        self.assertFalse(out["has_mx"])
        self.assertEqual(out["mx_hosts"], [])
        self.assertFalse(out["dns_error"])

    async def test_placeholder_email_rejected(self):
        res = await EmailVerificationService.verify_email("you@company.com", policy={})
        self.assertFalse(res["valid"])
        self.assertEqual(res["reason"], "placeholder_address")


if __name__ == "__main__":
    unittest.main()
