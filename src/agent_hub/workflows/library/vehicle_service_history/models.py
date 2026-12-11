"""The service-history output contract, shaped for the Vahan Service History report template.

Field names follow the canonical names in the "Parameters - Data Dictionry" sheet (Service History data
workbook) wherever the dictionary has the field. Fields the report template needs but the dictionary does
not define (registration record, ownership and finance, the repair action and body panel, discount, key
work) keep template-derived names. ``docs/implementation/vahan-report-field-mapping.md`` maps every
template field to a path here or to the derivation the report system applies.

The AI service only extracts and classifies. Totals, counts, repeat patterns and the health score are
computed downstream from ``service_visits``, so the report cannot contradict itself.
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field

Severity = Literal["error", "warning", "info"]
LineType = Literal["labour", "part", "other"]
Position = Literal["Front", "Rear", "LH", "RH", "Front LH", "Front RH", "Rear LH", "Rear RH"]


class Source(BaseModel):
    document: str
    page: int | None = None


class Vehicle(BaseModel):
    # Vehicle & Identification (data dictionary).
    vin: str | None = None
    registration_number: str | None = None
    make: str | None = None
    model: str | None = None
    variant: str | None = None
    model_year: int | None = None  # template "Manufacture Year"
    engine_number: str | None = None
    fuel_type: str | None = None
    # Key specifications (template; usually from the registration record, rarely in service documents).
    body_type: str | None = None
    transmission: str | None = None
    engine_capacity_cc: int | None = None
    seating_capacity: int | None = None
    color: str | None = None
    # Registration details (template).
    vehicle_category: str | None = None  # e.g. Private Vehicle
    registration_date: str | None = None  # YYYY-MM-DD
    original_delivery_date: str | None = None  # YYYY-MM-DD, new car handed to its first owner (Audi "Nadcon")
    registration_state: str | None = None
    rto: str | None = None
    rc_status: str | None = None
    # Ownership (customer_name and ownership_sequence are dictionary fields) and finance (template).
    customer_name: str | None = None
    ownership_sequence: int | None = None  # template "Number of Owners"
    ownership_type: str | None = None
    financer_name: str | None = None
    financing_status: str | None = None
    loan_type: str | None = None
    # Sale and cover as the dealer file prints them (Citroën: Selling Dealer, Basic / Extended Warranty and
    # RSA Plan start and end dates); the report says whether each cover is still active on the report date.
    selling_dealer_name: str | None = None
    selling_dealer_city: str | None = None
    warranty_start_date: str | None = None  # YYYY-MM-DD, the maker's basic warranty
    warranty_end_date: str | None = None
    extended_warranty_start_date: str | None = None
    extended_warranty_end_date: str | None = None
    rsa_start_date: str | None = None  # road-side assistance plan
    rsa_end_date: str | None = None
    # Step A5: who set each field: "service_record" (read from a document), "format_profile" / "vin_decode"
    # (the make from the export's format, the make or model year from the VIN), "model_name" (fuel from the
    # model name), "make_lineup" (fuel from a make that sells one kind in India, Fix 6), "service_text" (fuel
    # named in the visits' service names, Fix 6), "model_repair"
    # (step E8, re-checked by E9). The backend adds "vahan" and "manual" (see the DB data dictionary).
    field_origins: dict[str, str] = Field(default_factory=dict)
    source: list[Source] = Field(default_factory=list)


class ServiceLine(BaseModel):
    """One labour operation or one part on a visit (dictionary "Operations" and "Parts" domains)."""

    line_type: LineType | None = None
    operation_code: str | None = None
    operation_description: str | None = None
    labor_hours: float | None = None
    part_number: str | None = None
    part_description: str | None = None
    part_quantity: float | None = None
    part_unit_price: float | None = None
    amount: float | None = None
    # Who paid this line, one of the visit's settlement types (Citroën "Issue Type": a warranty shock absorber
    # on a customer-paid visit). None when the record prints no billing per line.
    billing_type: str | None = None
    # Classification (template "Component Intervention Register" and "Accident & Body Repair").
    component: str | None = None
    action: str | None = None
    body_panel: str | None = None
    position: Position | None = None  # side or end of a non-body component: "Brake Pads (Front)"
    view: str | None = None  # front / rear / left / right / top, from the body panel
    source: Source


class ServiceVisit(BaseModel):
    """One workshop visit: one repair order and/or invoice (template "Service History Timeline")."""

    repair_order_number: str | None = None
    invoice_number: str | None = None
    service_date: str | None = None  # YYYY-MM-DD
    delivery_date: str | None = None  # YYYY-MM-DD
    odometer_reading: int | None = None
    dealer_name: str | None = None
    dealer_code: str | None = None
    dealer_city: str | None = None
    service_advisor: str | None = None
    customer_complaint: str | None = None
    service_type: str | None = None  # template enum
    service_package: str | None = None  # scheduled service as written: "3rd Service", "1st Free Service"
    service_number: int | None = None  # 3 for "3rd Service"; compared with the maker's service schedule
    settlement_type: str | None = None  # template "Billing Type" enum
    key_work: list[str] = Field(default_factory=list)  # template "Key Work Performed" bullets
    total_parts_amount: float | None = None
    total_labor_amount: float | None = None
    discount_amount: float | None = None
    tax_amount: float | None = None
    total_invoice_amount: float | None = None
    next_service_due_date: str | None = None  # YYYY-MM-DD
    lines: list[ServiceLine] = Field(default_factory=list)
    source: list[Source] = Field(default_factory=list)


class Extra(BaseModel):
    value: Any = None
    source: Source


class ReviewItem(BaseModel):
    severity: Severity
    code: str
    path: str
    message: str
    source: list[Source] = Field(default_factory=list)


class DocumentCoverage(BaseModel):
    document: str
    file_id: str | None = None
    kind: str | None = None
    status: str | None = None
    pages: int = 0
    low_quality_pages: list[int] = Field(default_factory=list)
    sha256: str | None = None
    path: str | None = None  # "T" spreadsheet read by columns, "D" document path; None when not read


class ServiceHistory(BaseModel):
    vehicle: Vehicle
    service_visits: list[ServiceVisit]
    extras: dict[str, Extra]
    review: list[ReviewItem]
    documents: list[DocumentCoverage]
