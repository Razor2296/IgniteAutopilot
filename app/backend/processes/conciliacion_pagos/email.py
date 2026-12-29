"""Payment-specific email copy, document cards and delivery eligibility."""

import html
import re
from decimal import Decimal, InvalidOperation

from backend.core.i18n import tr_language
from backend.core.logging_setup import get_logger
from backend.core.module_config import config_text, module_value
from backend.core.schemas import RunNotification
from backend.processes.conciliacion_pagos.handler import SUMMARY_METRIC_KEYS
from backend.processes.conciliacion_pagos.schemas import PaymentNotification
from backend.processes.contracts import EmailContent

logger = get_logger("processes.conciliacion_pagos.email")

TEMPLATE = config_text("templates/run_email_reconciliation.html")
"""HTML shell for payment-reconciliation run notifications."""

DECISION_PILL_STATES = module_value("notifier", "decision_pill_states", use_case="conciliacion_pagos")
"""Map each payment decision to a shared email status style."""

DOCUMENT_CARD_PATTERNS = {
    kind: re.compile(pattern)
    for kind, pattern in module_value("notifier", "document_card_patterns", use_case="conciliacion_pagos").items()
}
"""Parsers that turn each document result line into a structured email card."""

DOCUMENT_ACCENTS = module_value("notifier", "document_accents", use_case="conciliacion_pagos")
"""Card style family for each document-result marker."""


def matches(notification: RunNotification) -> bool:
    """Recognize legacy reports without an explicit email module."""
    return bool(getattr(notification, "documents", None) or getattr(notification, "batch_id", "") or
                (notification.metrics and all(key in notification.metrics for key in SUMMARY_METRIC_KEYS)))


def should_send(notification: PaymentNotification) -> bool:
    """Only saved decisions generate mail, never a second run summary."""
    return bool(notification.decision_status)


def needs_attention(notification: PaymentNotification) -> bool:
    """Flag data-quality problems for the owner."""
    return any(item.get("needs_attention", item.get("outcome") in ("unusable", "review", "not_in_registry"))
               for item in notification.items)


def partial(notification: PaymentNotification) -> bool:
    """Show remaining publication and advice work in the status."""
    return notification.azure_mirror == "pending" or bool(notification.pending_steps)


def parse_document_card(line: str) -> dict[str, str]:
    """Split one reconciliation result line into badge, id, amount and detail fields."""
    marker = line[0] if line else ""
    kind = DOCUMENT_ACCENTS.get(marker, "pending")
    pattern = DOCUMENT_CARD_PATTERNS.get(kind)
    match = pattern.match(line) if pattern is not None else None
    if match is None:
        return {"kind": kind, "id": line, "amount": "", "detail": line, "raw": line}
    data = {key: (value or "").strip() for key, value in match.groupdict().items()}
    data["kind"] = kind
    data["raw"] = line
    return data


def summary_paragraph(language: str, metrics: dict[str, int], fallback: str = "") -> str:
    """Build a one-paragraph summary from reconciliation counts when available."""
    if not metrics or any(key not in metrics for key in SUMMARY_METRIC_KEYS):
        return fallback
    if metrics["matched"] and not any(metrics[key] for key in SUMMARY_METRIC_KEYS if key != "matched"):
        return tr_language(language, "run_email_all_matched", matched=metrics["matched"])
    return tr_language(
        language,
        "run_email_summary_paragraph",
        **{key: int(metrics[key]) for key in SUMMARY_METRIC_KEYS},
    )


def documents_block_html(language: str, documents: list[str], theme: dict[str, str],
                         batch_id: str = "", process_date: str = "") -> str:
    """Structured cards for every processed document from the reconciliation output."""
    if not documents:
        return ""
    label = html.escape(tr_language(language, "run_email_documents_label"))
    rows = []
    for line in documents:
        card = parse_document_card(line)
        kind = card["kind"]
        badge = html.escape(tr_language(language, f"run_email_doc_badge_{kind}"))
        amount = card.get("amount") or ""
        amount_html = (
            html.escape(tr_language(language, "run_email_amount_prefix", amount=amount, currency=card.get("currency", "")).strip())
            if amount else ""
        )
        if kind == "matched":
            detail = tr_language(
                language, "run_email_doc_matched_detail",
                paid=card.get("paid") or amount, date=card.get("date") or "—", meta=card.get("meta") or "",
            )
        elif kind == "review":
            detail = tr_language(
                language, "run_email_doc_review_detail",
                paid=card.get("paid") or "—", date=card.get("date") or "—", meta=card.get("meta") or "",
            )
        elif kind == "pending":
            detail = tr_language(language, "run_email_doc_pending_detail", detail=card.get("detail") or "—")
        elif kind == "unidentified":
            detail = tr_language(
                language, "run_email_doc_unidentified_detail",
                date=card.get("date") or "—", source=card.get("source") or "—",
            )
        else:
            detail = card.get("raw") or line
        rows.append(
            "<tr><td style='padding-bottom:10px'>"
            f"<table role='presentation' width='100%' cellpadding='0' cellspacing='0' border='0' "
            f"style='background-color:{theme[f'doc_{kind}_bg']};border:1px solid {theme[f'doc_{kind}_border']};"
            f"border-left:4px solid {theme[f'doc_{kind}_bar']};border-radius:12px'>"
            "<tr><td style='padding:12px 14px'>"
            "<table role='presentation' width='100%' cellpadding='0' cellspacing='0' border='0'><tr>"
            "<td style='vertical-align:middle'>"
            f"<span style='display:inline-block;padding:2px 8px;border-radius:6px;background-color:{theme[f'doc_{kind}_badge_bg']};"
            f"color:{theme[f'doc_{kind}_badge_fg']};font-size:11px;font-weight:700'>{badge}</span>"
            f"<span style='margin-left:6px;font-weight:700;font-size:13px;color:{theme['header_bg']}'>"
            f"{html.escape(card.get('id') or line)}</span></td>"
            f"<td align='right' style='vertical-align:middle;font-family:Consolas,Courier New,monospace;"
            f"font-size:14px;font-weight:700;color:{theme[f'doc_{kind}_badge_fg']}'>{amount_html}</td>"
            f"</tr><tr><td colspan='2' style='padding-top:6px;font-size:12px;color:{theme['muted']};line-height:1.45'>"
            f"{html.escape(detail)}</td></tr></table></td></tr></table></td></tr>"
        )
    return (
        "<tr><td style='padding:18px 32px 12px'>"
        "<table role='presentation' width='100%' cellpadding='0' cellspacing='0' border='0' style='margin-bottom:12px'>"
        "<tr><td>"
        f"<span style='font-size:11px;font-weight:700;letter-spacing:0.12em;text-transform:uppercase;"
        f"color:{theme['accent_deep']}'>{label}</span></td>"
        "</tr></table>"
        f"<table role='presentation' width='100%' cellpadding='0' cellspacing='0' border='0'>{''.join(rows)}</table>"
        "</td></tr>"
    )


def decision_detail(notice: PaymentNotification, language: str, theme: dict[str, str]) -> tuple[str, str]:
    """Group movements by their stored outcome and currency. Keep data-quality issues separate."""
    lines, blocks = [], []
    labels = {"matched": "run_email_doc_badge_matched" if notice.decision_status == "approved" else "decision_proposed",
              "review": "decision_verify", "pending": "decision_unpaid", "unidentified": "decision_unidentified",
              "not_in_registry": "decision_unregistered", "bank_charge": "decision_bank_charge",
              "no_charge": "decision_no_charge"}
    for outcome, label in labels.items():
        rows = [item for item in notice.items if item.get("outcome") == outcome]
        if not rows:
            continue
        totals: dict[str, Decimal] = {}
        details, cells = [], []
        for row in rows:
            currency = str(row.get("currency") or "")
            raw = row.get("invoice_total") if row.get("invoice_total") is not None else row.get("payment_amount")
            amount = ""
            try:
                number = Decimal(str(raw))
                if number.is_finite():
                    amount = f"{number:,.2f} {currency}".strip()
                    if currency:
                        totals[currency] = totals.get(currency, Decimal(0)) + number
            except InvalidOperation:
                logger.debug("No numeric amount in reconciliation item")
            details.append(" · ".join(str(value) for value in (
                row.get("invoice_number"), amount, row.get("payment_reference"), row.get("payment_date")) if value))
            invoice, reference, date = (html.escape(str(row.get(key) or "")) for key in (
                "invoice_number", "payment_reference", "payment_date"))
            cells.append(
                f"<tr><td style='padding:10px 8px;border-bottom:1px solid {theme['border']};word-break:break-word'>"
                f"<strong>{invoice or reference}</strong>"
                + (f"<div style='color:{theme['muted']};font-size:12px'>{reference}</div>" if invoice and reference else "")
                + f"</td><td align='right' style='padding:10px 8px;border-bottom:1px solid {theme['border']}'>"
                f"<strong>{html.escape(amount)}</strong><div style='color:{theme['muted']};font-size:12px'>{date}</div></td></tr>"
            )
        heading = " · ".join([tr_language(language, label), str(len(rows)),
                              *(f"{value:,.2f} {key}" for key, value in sorted(totals.items()))])
        lines.extend([heading, *details])
        blocks.append(
            f"<div style='padding:10px 8px;background:{theme['request_bg']};font-weight:700'>{html.escape(heading)}</div>"
            f"<table role='presentation' width='100%' cellpadding='0' cellspacing='0' style='table-layout:fixed'>"
            + "".join(cells) + "</table>")
    missing = [item for item in notice.items if item.get("outcome") == "unusable"]
    if missing:
        warning = tr_language(language, "decision_missing", count=len(missing))
        numbers = [str(item["invoice_number"]) for item in missing if item.get("invoice_number")]
        if numbers:
            warning += " " + tr_language(language, "decision_invoices") + " · " + ", ".join(numbers)
        lines.insert(0, warning)
        blocks.insert(0, f"<div style='padding:12px;background:{theme['result_bg']};border-left:4px solid "
                         f"{theme['warning']}'>{html.escape(warning)}</div>")
    body = "".join(f"<tr><td style='padding:8px 32px 16px;color:{theme['paragraph']};font-size:14px'>{block}</td></tr>"
                   for block in blocks)
    return body, "\n".join(lines)


def content(notification: PaymentNotification, language: str, theme: dict[str, str], title: str, dated: str) -> EmailContent:
    """Build decision or summary content without performing delivery."""
    decision = notification.decision_status
    if decision:
        title = tr_language(language, "decision_live" if notification.operational else
                            "decision_review" if notification.advisory else "decision_test")
        message = "review" if notification.advisory and decision != "pending" else decision
        paragraph = tr_language(language, f"decision_{message}_text")
        documents_block, plain_documents = decision_detail(notification, language, theme)
        if decision == "pending" and any(item.get("outcome") == "pending" for item in notification.items) and not any(
                item.get("outcome") in ("matched", "review") for item in notification.items):
            paragraph = tr_language(language, "decision_no_match") + " " + paragraph
        if decision == "approved" and notification.azure_mirror in ("confirmed", "pending"):
            paragraph += " " + tr_language(language, "decision_dashboard_" + notification.azure_mirror)
        if notification.documents and not plain_documents:
            paragraph += " " + tr_language(language, "decision_invoices") + " · " + ", ".join(notification.documents)
        metrics = {}
    else:
        metrics = dict(notification.metrics)
        paragraph = summary_paragraph(language, metrics, notification.summary)
        if "neon" in notification.pending_steps:
            paragraph += " " + tr_language(language, "run_email_save_pending")
        elif notification.azure_mirror in ("confirmed", "pending") or "azure" in notification.pending_steps:
            mirror = notification.azure_mirror or "pending"
            paragraph = f"{paragraph} {tr_language(language, f'run_email_azure_mirror_{mirror}')}".strip()
        if "foundry" in notification.pending_steps:
            paragraph += " " + tr_language(language, "run_email_advice_pending")
        if notification.review_notice:
            paragraph += " " + tr_language(language, "run_email_review_needed")
        documents_block = documents_block_html(
            language, notification.documents, theme, notification.batch_id, dated,
        )
        plain_documents = "\n".join(notification.documents)
    return EmailContent(title, paragraph, metrics, documents_block, plain_documents,
                        pill_state=DECISION_PILL_STATES.get(decision))


def attachment_paths(notification: PaymentNotification) -> list[str]:
    """Expose only reports eligible for this decision state."""
    if notification.advisory:
        return []
    return notification.files if notification.decision_status in (None, "approved") else []


def reference_label(notification: PaymentNotification, language: str) -> str:
    """Provide the optional batch label for the common layout."""
    return tr_language(language, "run_email_batch_chip", batch=notification.batch_id) if notification.batch_id else ""


def diagnostic(answer: str) -> bool:
    """Recognize raw publication logs in otherwise general run summaries."""
    return bool(re.search(module_value("notifier", "mirror_log_pattern", use_case="conciliacion_pagos"), answer or ""))
