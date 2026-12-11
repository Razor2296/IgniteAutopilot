"""Regression tests for the electronic invoice attachment format."""

import pytest
from defusedxml.common import DTDForbidden
from functions.payment_ingestion.ubl_invoice import extract_ubl_invoice


def test_extracts_invoice_identity_and_total_from_ubl() -> None:
    """Return reconciliation fields without asking the extraction API to process XML."""
    content = b"""<Invoice xmlns="urn:oasis:names:specification:ubl:schema:xsd:Invoice-2"
          xmlns:cbc="urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2"
          xmlns:cac="urn:oasis:names:specification:ubl:schema:xsd:CommonAggregateComponents-2">
      <cbc:ID>BB64-64501989</cbc:ID><cbc:IssueDate>2026-12-01</cbc:IssueDate>
      <cbc:DocumentCurrencyCode>PEN</cbc:DocumentCurrencyCode>
      <cac:LegalMonetaryTotal><cbc:PayableAmount>42.50</cbc:PayableAmount></cac:LegalMonetaryTotal>
    </Invoice>"""
    row = extract_ubl_invoice(content, "Invoice_Standard")["extracted_info"][0]
    assert (row["Numero_Factura"], row["Moneda"], row["Importe_Total"]) == ("BB64-64501989", "PEN", "42.50")
    assert row["Total_Factura"] == "42.50"


def test_rejects_xml_document_type_declarations() -> None:
    """Prevent an attachment from resolving entities or fetching external material."""
    with pytest.raises(DTDForbidden):
        extract_ubl_invoice(b'<!DOCTYPE Invoice SYSTEM "file:///example"><Invoice/>', "Invoice_Standard")
