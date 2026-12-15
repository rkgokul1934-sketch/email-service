"""Unit tests for Phase 3 DomainHealthService (DNS + DNSBL + Guardrails)."""
import unittest
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

from app.models.domain_health import DomainHealthSnapshot
from app.models.sender_identity import SenderIdentity
from app.services.domain_health_service import DomainHealthService
from app.services.email_sender_service import EmailSenderService


class TestDomainHealthService(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.client_id = uuid.uuid4()
        self.sender = SenderIdentity()
        self.sender.id = uuid.uuid4()
        self.sender.client_id = self.client_id
        self.sender.email = "alex@acme-outreach.com"
        self.sender.domain = "acme-outreach.com"
        self.sender.smtp_host = "smtp.acme-outreach.com"
        self.sender.is_active = True
        self.sender.is_verified = False
        self.sender.health_score = 100
        self.sender.stats = {}
        self.sender.settings = {}

    def test_check_dns_sync_passes_all_records(self):
        mock_resolver = MagicMock()

        def fake_resolve(name, rtype):
            if name == "acme-outreach.com" and rtype == "TXT":
                return ['"v=spf1 include:_spf.google.com ~all"']
            if name == "_dmarc.acme-outreach.com" and rtype == "TXT":
                return ['"v=DMARC1; p=reject; rua=mailto:dmarc@acme-outreach.com"']
            if name == "google._domainkey.acme-outreach.com" and rtype == "TXT":
                return ['"v=DKIM1; k=rsa; p=MIIBIj..."']
            if name == "acme-outreach.com" and rtype == "MX":
                mx = MagicMock()
                mx.exchange = "aspmx.l.google.com."
                return [mx]
            raise Exception("NXDOMAIN")

        mock_resolver.resolve.side_effect = fake_resolve

        with patch("app.services.domain_health_service._new_resolver", return_value=mock_resolver):
            res = DomainHealthService._check_dns_sync("acme-outreach.com")

        self.assertEqual(res["spf_status"], "pass")
        self.assertEqual(res["dkim_status"], "pass")
        self.assertEqual(res["dmarc_status"], "pass")
        self.assertEqual(res["dmarc_policy"], "reject")
        self.assertTrue(res["mx_found"])
        self.assertEqual(res["records"]["dkim"]["selector"], "google")

    def test_dnsbl_ignores_spamhaus_resolver_error_codes(self):
        mock_resolver = MagicMock()
        # Spamhaus public-resolver block code must NOT mark domain as blacklisted
        mock_resolver.resolve.return_value = ["127.255.255.254"]

        with patch("app.services.domain_health_service._new_resolver", return_value=mock_resolver), \
             patch("app.services.domain_health_service.socket.gethostbyname", return_value="198.51.100.25"):
            res = DomainHealthService._check_dnsbl_sync("acme-outreach.com", "smtp.acme-outreach.com")

        self.assertEqual(res["blacklist_status"], "clean")
        self.assertEqual(res["listed_on"], [])

    def test_dnsbl_detects_real_listing(self):
        mock_resolver = MagicMock()

        def fake_resolve(qhost, rtype):
            if qhost == "acme-outreach.com.dbl.spamhaus.org":
                return ["127.0.1.2"]
            raise Exception("NXDOMAIN")

        mock_resolver.resolve.side_effect = fake_resolve

        with patch("app.services.domain_health_service._new_resolver", return_value=mock_resolver), \
             patch("app.services.domain_health_service.socket.gethostbyname", return_value="127.0.0.1"):
            res = DomainHealthService._check_dnsbl_sync("acme-outreach.com", "localhost")

        self.assertEqual(res["blacklist_status"], "blacklisted")
        self.assertEqual(len(res["listed_on"]), 1)
        self.assertEqual(res["listed_on"][0]["zone"], "dbl.spamhaus.org")

    async def test_check_sender_domain_persists_snapshot(self):
        mock_db = AsyncMock()
        added = []
        mock_db.add = MagicMock(side_effect=lambda obj: added.append(obj))

        # 24h sent=50, bounced=1, complaints=0
        res_sent = MagicMock(); res_sent.scalar.return_value = 50
        res_bounced = MagicMock(); res_bounced.scalar.return_value = 1
        res_comp = MagicMock(); res_comp.scalar.return_value = 0
        mock_db.execute.side_effect = [res_sent, res_bounced, res_comp]

        dns_mock = {
            "domain": "acme-outreach.com",
            "records": {
                "spf": {"found": True, "value": "v=spf1 ~all"},
                "dkim": {"found": True, "selector": "google", "value": "v=DKIM1"},
                "dmarc": {"found": True, "policy": "quarantine", "value": "v=DMARC1; p=quarantine"},
                "mx": {"found": True, "servers": ["aspmx.l.google.com"]},
            },
            "spf_status": "pass",
            "dkim_status": "pass",
            "dmarc_status": "pass",
            "dmarc_policy": "quarantine",
            "mx_found": True,
        }
        dnsbl_mock = {
            "blacklist_status": "clean",
            "listed_on": [],
            "checked_zones": ["dbl.spamhaus.org", "zen.spamhaus.org"],
            "smtp_ip": "198.51.100.25",
        }

        with patch.object(DomainHealthService, "check_dns_records", AsyncMock(return_value=dns_mock)), \
             patch.object(DomainHealthService, "check_dnsbl_blacklists", AsyncMock(return_value=dnsbl_mock)):
            out = await DomainHealthService.check_sender_domain(mock_db, self.sender, save_snapshot=True)

        self.assertTrue(out["is_verified"])
        self.assertEqual(out["blacklist_status"], "clean")
        self.assertEqual(out["health_score"], 100.0)
        self.assertTrue(self.sender.is_verified)
        self.assertEqual(len(added), 1)
        self.assertIsInstance(added[0], DomainHealthSnapshot)
        self.assertEqual(added[0].spf_status, "pass")
        self.assertEqual(added[0].blacklist_status, "clean")

    async def test_guardrails_block_blacklisted_and_pause_high_complaint_rate(self):
        # 1. Blacklisted snapshot blocks immediately
        mock_db = AsyncMock()
        blacklisted_snap = DomainHealthSnapshot(
            client_id=self.client_id,
            domain="acme-outreach.com",
            sender_id=self.sender.id,
            spf_status="pass",
            dkim_status="pass",
            dmarc_status="pass",
            blacklist_status="blacklisted",
        )
        res_snap = MagicMock()
        res_snap.scalar_one_or_none.return_value = blacklisted_snap
        mock_db.execute.return_value = res_snap

        policy = {
            "deliverability_guardrails": {
                "require_dns_verification": True,
                "blacklist_check_enabled": True,
                "auto_pause_on_breach": True,
                "max_bounce_rate_percent": 5,
                "max_complaint_rate_percent": 0.1,
                "cooldown_hours": 24,
            }
        }
        skip = await EmailSenderService._check_sender_guardrails(self.sender, policy, mock_db)
        self.assertIsNotNone(skip)
        self.assertIn("blacklisted", skip.lower())

        # 2. High complaint rate pauses sender
        mock_db2 = AsyncMock()
        clean_snap = DomainHealthSnapshot(
            client_id=self.client_id,
            domain="acme-outreach.com",
            sender_id=self.sender.id,
            spf_status="pass",
            dkim_status="pass",
            dmarc_status="pass",
            blacklist_status="clean",
        )
        r1 = MagicMock(); r1.scalar_one_or_none.return_value = clean_snap  # DNS check
        r2 = MagicMock(); r2.scalar_one_or_none.return_value = clean_snap  # Blacklist check
        r3 = MagicMock(); r3.scalar.return_value = 20  # total_attempted >= 10
        r4 = MagicMock(); r4.scalar.return_value = 0   # bounced_count
        r5 = MagicMock(); r5.scalar.return_value = 1   # complaint_count -> 5.0% > 0.1%
        mock_db2.execute.side_effect = [r1, r2, r3, r4, r5]

        skip2 = await EmailSenderService._check_sender_guardrails(self.sender, policy, mock_db2)
        self.assertIsNotNone(skip2)
        self.assertIn("complaint rate", skip2.lower())
        self.assertFalse(self.sender.is_active)
        self.assertIn("paused_until", self.sender.stats)

    async def test_guardrails_respect_breach_reset_at_after_reactivation(self):
        from datetime import datetime, timezone
        from app.services.email_sender_service import EmailSenderService

        mock_db = AsyncMock()
        self.sender.is_active = True
        self.sender.stats = {
            "breach_reset_at": datetime.now(timezone.utc).isoformat(),
        }
        r_count = MagicMock()
        r_count.scalar.return_value = 0  # No attempts since reactivation
        mock_db.execute.return_value = r_count

        policy = {
            "deliverability_guardrails": {
                "require_dns_verification": False,
                "blacklist_check_enabled": False,
                "auto_pause_on_breach": True,
                "max_bounce_rate_percent": 5,
            }
        }
        skip = await EmailSenderService._check_sender_guardrails(self.sender, policy, mock_db)
        self.assertIsNone(skip)


if __name__ == "__main__":
    unittest.main()
