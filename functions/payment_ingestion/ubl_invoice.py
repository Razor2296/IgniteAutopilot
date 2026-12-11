"""Read signed or unsigned UBL invoice fields without resolving external entities."""

from defusedxml.ElementTree import fromstring


def extract_ubl_invoice(content: bytes, template: str) -> dict:
    """Return the fields consumed by reconciliation from a UBL invoice or boleta."""
    root = fromstring(content, forbid_dtd=True)
    if root.tag != "{urn:oasis:names:specification:ubl:schema:xsd:Invoice-2}Invoice":
        raise ValueError("XML is not a UBL invoice")
    payable_amount = root.findtext("{*}LegalMonetaryTotal/{*}PayableAmount", default="")
    fields = {
        "Numero_Factura": root.findtext("{*}ID", default=""),
        "Fecha_Factura": root.findtext("{*}IssueDate", default=""),
        "Emisor": root.findtext("{*}AccountingSupplierParty/{*}Party/{*}PartyLegalEntity/{*}RegistrationName", default=""),
        "RFC_Emisor": root.findtext("{*}AccountingSupplierParty/{*}Party/{*}PartyIdentification/{*}ID", default=""),
        "Receptor": root.findtext("{*}AccountingCustomerParty/{*}Party/{*}PartyLegalEntity/{*}RegistrationName", default=""),
        "Moneda": root.findtext("{*}DocumentCurrencyCode", default=""),
        "Importe_Total": payable_amount,
        "Total_Factura": payable_amount,
    }
    if not all(fields[key].strip() for key in ("Numero_Factura", "Fecha_Factura", "Moneda", "Importe_Total")):
        raise ValueError("UBL invoice is missing required reconciliation fields")
    return {"template_used": template, "extracted_info": [fields], "metadata": {"llm_provider": "ubl"}}
