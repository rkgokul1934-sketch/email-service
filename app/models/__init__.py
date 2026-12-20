"""Email Service - Models Registry"""
from app.models.email_draft import EmailDraft
from app.models.email_template import EmailTemplate
from app.models.email_document import EmailDocument
from app.models.sender_identity import SenderIdentity
from app.models.email_send_job import EmailSendJob
from app.models.email_tracking_event import EmailTrackingEvent
from app.models.email_suppression import EmailSuppression
from app.models.domain_health import DomainHealthSnapshot
from app.models.campaign_sender import CampaignSender
from app.models.warm_up_log import WarmUpLog
from app.models.billing_outbox import BillingOutbox
from app.models.warmup_pool_message import WarmupPoolMessage
from app.models.local_user import LocalUser
from app.models.local_lead import LocalLead
from app.models.local_soul import LocalSoul
from app.models.email_policy import EmailPolicy

__all__ = [
    "EmailDraft", "EmailTemplate", "EmailDocument", "SenderIdentity", "EmailSendJob",
    "EmailTrackingEvent", "EmailSuppression",
    "DomainHealthSnapshot", "WarmUpLog", "CampaignSender", "BillingOutbox",
    "WarmupPoolMessage", "LocalUser", "LocalLead", "LocalSoul", "EmailPolicy",
]
