"""
Document Selector Service
AI-powered runtime selection of email documents based on email content
and recipient context. Uses document description + use_when fields for matching.
"""
import json
import logging
from typing import List, Dict, Any, Optional

from app.models.email_document import EmailDocument

logger = logging.getLogger(__name__)


class DocumentSelector:
    """
    Evaluates a pool of documents against email content to decide which
    (if any) should be attached. Uses a scoring approach:

    1. Tag-based matching (fast, no AI call) — matches document tags
       against recipient data fields (industry, role, company type)
    2. Description-based matching — compares document use_when instructions
       against the email content semantically

    Falls back to tag-only matching when AI provider is unavailable.
    """

    @classmethod
    async def select_documents(
        cls,
        email_subject: str,
        email_body: str,
        recipient_data: dict,
        candidates: List[EmailDocument],
        max_attachments: int = 2,
    ) -> Dict[str, Any]:
        """
        Select the best documents to attach given the email context.

        Returns:
          {
            "selected": [{ id, name, filename, confidence, reason }],
            "skipped": [{ id, name, reason }],
          }
        """
        if not candidates:
            return {"selected": [], "skipped": []}

        # Try AI-powered selection first, fall back to tag matching
        try:
            return await cls._ai_select(
                email_subject, email_body, recipient_data,
                candidates, max_attachments,
            )
        except Exception as e:
            logger.warning(f"AI document selection failed, using tag fallback: {e}")
            return cls._tag_select(
                email_subject, email_body, recipient_data,
                candidates, max_attachments,
            )

    @classmethod
    async def _ai_select(
        cls,
        email_subject: str,
        email_body: str,
        recipient_data: dict,
        candidates: List[EmailDocument],
        max_attachments: int,
    ) -> Dict[str, Any]:
        """
        AI-powered selection using the configured AI provider.
        Builds a prompt with document metadata and email context,
        asks the AI to rank and select documents.
        """
        # Build document descriptions for the prompt
        doc_descriptions = []
        for i, doc in enumerate(candidates):
            desc = f"Document {i+1}:\n"
            desc += f"  Name: {doc.name}\n"
            desc += f"  File: {doc.original_filename} ({doc.content_type})\n"
            desc += f"  Description: {doc.description or 'No description'}\n"
            desc += f"  Tags: {', '.join(doc.tags) if doc.tags else 'None'}\n"
            desc += f"  Use When: {doc.use_when or 'No specific instruction'}\n"
            desc += f"  File Size: {doc.file_size // 1024}KB"
            doc_descriptions.append(desc)

        # Build recipient context
        recipient_ctx = "\n".join(
            f"  {k}: {v}" for k, v in recipient_data.items() if v
        ) if recipient_data else "  No recipient data available"

        prompt = f"""You are an email attachment selector. Your job is to decide which documents (if any) should be attached to an outreach email to maximize relevance and engagement.

RULES:
- Only attach documents that are genuinely relevant to the recipient and email content
- Attaching irrelevant documents hurts conversion rates — when in doubt, don't attach
- Maximum {max_attachments} attachment(s)
- Consider the recipient's industry, role, and company when matching
- Read each document's "Use When" instruction carefully

EMAIL CONTEXT:
  Subject: {email_subject}
  Body: {email_body[:500]}

RECIPIENT:
{recipient_ctx}

AVAILABLE DOCUMENTS:
{chr(10).join(doc_descriptions)}

Respond with a JSON object:
{{
  "selections": [
    {{
      "document_index": <0-based index>,
      "confidence": <0.0 to 1.0>,
      "reason": "<brief explanation>"
    }}
  ]
}}

Only include documents with confidence >= 0.6. If no documents are relevant, return {{"selections": []}}.
Respond with ONLY the JSON, no other text."""

        # Try to use the configured Bedrock AI provider
        try:
            from app.core.ai_provider import bedrock_ai
            if not bedrock_ai.is_configured:
                raise RuntimeError("Bedrock AI not configured")

            chat_res = await bedrock_ai.chat_with_usage(
                messages=[{"role": "user", "content": prompt}],
                max_tokens=1200,
                temperature=0.3,
            )
            response_text = chat_res.text or ""

            # Extract JSON from response (handle markdown code blocks)
            json_str = response_text.strip()
            if json_str.startswith("```"):
                parts = json_str.split("```")
                json_str = parts[1] if len(parts) > 1 else json_str
                if json_str.startswith("json"):
                    json_str = json_str[4:]
            json_str = json_str.strip()
            if not json_str.startswith("{") and "{" in json_str and "}" in json_str:
                json_str = json_str[json_str.find("{"):json_str.rfind("}") + 1]

            result = json.loads(json_str)
            selections = result.get("selections", [])

            # Build response
            selected = []
            selected_indices = set()
            for sel in selections[:max_attachments]:
                idx = sel.get("document_index", -1)
                if 0 <= idx < len(candidates):
                    doc = candidates[idx]
                    selected.append({
                        "id": str(doc.id),
                        "name": doc.name,
                        "filename": doc.original_filename,
                        "content_type": doc.content_type,
                        "file_size": doc.file_size,
                        "confidence": sel.get("confidence", 0.7),
                        "reason": sel.get("reason", "AI selected"),
                    })
                    selected_indices.add(idx)

            skipped = [
                {
                    "id": str(doc.id),
                    "name": doc.name,
                    "reason": "Not relevant to email content",
                }
                for i, doc in enumerate(candidates)
                if i not in selected_indices
            ]

            return {"selected": selected, "skipped": skipped}

        except ImportError:
            logger.warning("AI provider not available, falling back to tag matching")
            raise
        except json.JSONDecodeError as e:
            logger.warning(f"Failed to parse AI response: {e}")
            raise

    @classmethod
    def _tag_select(
        cls,
        email_subject: str,
        email_body: str,
        recipient_data: dict,
        candidates: List[EmailDocument],
        max_attachments: int,
    ) -> Dict[str, Any]:
        """
        Fallback tag-based selection. Scores documents by matching their
        tags against recipient data values and email content keywords.
        """
        email_text = f"{email_subject} {email_body}".lower()
        recipient_values = {
            str(v).lower()
            for v in recipient_data.values()
            if v and isinstance(v, str)
        }

        scored = []
        for doc in candidates:
            score = 0.0
            reasons = []

            doc_tags = {t.lower() for t in (doc.tags or [])}

            # Match tags against recipient data
            for tag in doc_tags:
                for val in recipient_values:
                    if tag in val or val in tag:
                        score += 0.3
                        reasons.append(f"Tag '{tag}' matches recipient data")
                        break

            # Match tags against email content
            for tag in doc_tags:
                if tag in email_text:
                    score += 0.2
                    reasons.append(f"Tag '{tag}' found in email")

            # Match use_when keywords against email + recipient
            if doc.use_when:
                use_words = doc.use_when.lower().split()
                matches = sum(1 for w in use_words if len(w) > 3 and w in email_text)
                if matches > 0:
                    score += min(0.3, matches * 0.1)
                    reasons.append(f"{matches} use_when keywords matched")

            scored.append((doc, score, reasons))

        # Sort by score, filter >= 0.3, take top N
        scored.sort(key=lambda x: x[1], reverse=True)

        selected = []
        skipped = []
        for doc, score, reasons in scored:
            if score >= 0.3 and len(selected) < max_attachments:
                selected.append({
                    "id": str(doc.id),
                    "name": doc.name,
                    "filename": doc.original_filename,
                    "content_type": doc.content_type,
                    "file_size": doc.file_size,
                    "confidence": min(1.0, score),
                    "reason": "; ".join(reasons) if reasons else "Tag match",
                })
            else:
                skipped.append({
                    "id": str(doc.id),
                    "name": doc.name,
                    "reason": "Score too low" if score < 0.3 else "Max attachments reached",
                })

        return {"selected": selected, "skipped": skipped}
