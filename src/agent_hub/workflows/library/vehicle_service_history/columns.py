"""Spreadsheet column labels -> contract fields, for DMS service-history exports.

The labels are the "Raw OEM Field Variations" of the data dictionary ("Parameters - Data Dictionry" sheet)
plus the raw parameter names its OEM sheets (Audi, Volvo, Toyota, Tata, Skoda, Renault, Nissan, MG, Mahindra,
JLR, Isuzu, Hyundai, Honda, VW) list. Headers are compared after ``normalise_header``: lower case, every run
of non-alphanumeric characters made one space.

A column maps to one *role*: a vehicle field, a visit field, a line field, a tax component, a hint for the
classifier, or ``ignore`` (contact details are never copied). Columns with no role are reported as unused.
"""

from __future__ import annotations

import re

VEHICLE = "vehicle"
VISIT = "visit"
LINE = "line"
TAX = "tax"
HINT = "hint"
IGNORE = "ignore"

_LABELS: dict[tuple[str, str], tuple[str, ...]] = {
    # --- vehicle -------------------------------------------------------------------------------------
    (VEHICLE, "vin"): (
        "vin",
        "vin no",
        "vin number",
        "vin #",
        "chassis",
        "chassis no",
        "chassis number",
        "chassis #",
        "chassis serial no",
        "chass number",
        "frame number",
        "vehicle ident no",
        "vehicle identification number",
        "vin unique identifier",
    ),
    (VEHICLE, "registration_number"): (
        "reg no",
        "regn no",
        "registration",
        "registration no",
        "registration number",
        "plate no",
        "registration mark",
        "license plate",
        "veh reg no",
        "vehicle registration",
        "vehicle registration no",
        "vehicle registration number",
        "reg number",
    ),
    (VEHICLE, "make"): ("make", "oem", "brand", "manufacturer", "vehicle manufacturer", "vehicle line"),
    (VEHICLE, "model"): (
        "model",
        "car model",
        "model name",
        "model line",
        "vehicle model",
        "product line",
        "series",
    ),
    (VEHICLE, "variant"): (
        "variant",
        "trim",
        "spec level",
        "edition",
        "grade",
        "version",
        "model description",
        "mtoc description",
        "model trim",
    ),
    (VEHICLE, "model_year"): (
        "model year",
        "mfg year",
        "manufacturing year",
        "year of manufacture",
        "build year",
        "my",
    ),
    (VEHICLE, "engine_number"): (
        "engine no",
        "engine number",
        "engine",
        "engine id",
        "engine #",
        "motor serial",
        "powerplant number",
    ),
    (VEHICLE, "fuel_type"): ("fuel type", "fuel", "propulsion", "energy source"),
    (VEHICLE, "color"): ("color", "colour", "exterior color", "exterior colour", "exterior"),
    (VEHICLE, "transmission"): ("transmission", "gearbox", "transmission type"),
    (VEHICLE, "body_type"): ("body type",),
    (VEHICLE, "seating_capacity"): ("seating capacity",),
    (VEHICLE, "engine_capacity_cc"): ("engine capacity", "engine cc", "cubic capacity"),
    (VEHICLE, "customer_name"): (
        "customer name",
        "owner name",
        "registered party",
        "owned by",
        "customer",
    ),
    (VEHICLE, "original_delivery_date"): (
        "delivery date nadcon",
        "vehicle delivery date",
        "new vehicle delivery date",
        "sale date",
        "date of sale",
        "sold date",
        "retail date",
    ),
    # Skoda "Sold Dealer Name" (the dealer code column "Sold Dealer" stays an extra).
    (VEHICLE, "selling_dealer_name"): ("sold dealer name", "selling dealer name", "selling dealer"),
    (VEHICLE, "ownership_sequence"): (
        "ownership sequence",
        "owner number",
        "owner no",
        "no of owners",
        "number of owners",
    ),
    # --- visit ---------------------------------------------------------------------------------------
    (VISIT, "repair_order_number"): (
        "ro no",
        "ro number",
        "ro num",
        "ro",
        "ro #",
        "r o no",
        "ro numbers",
        "repair order",
        "repair order no",
        "repair order number",
        "repair order #",
        "job card no",
        "job card number",
        "jc no",
        "jc number",
        "job no",
        "job order no",
        "job order number",
        "work order id",
        "work order no",
        "dms order no",
    ),
    (VISIT, "invoice_number"): (
        "invoice no",
        "invoice number",
        "invoice",
        "invoice numbers",
        "inv",
        "inv no",
        "bill no",
        "bill number",
        "tax invoice no",
        "fin doc no",
        "billing invoice no",
        "cash receipt id",
    ),
    (VISIT, "service_date"): (
        "service date",
        "ro date",
        "r o date",
        "ro open date",
        "ro creation date",
        "ro creation dates",
        "repair order date",
        "repair order creation date",
        "visit date",
        "in date",
        "booking date",
        "job order date",
        "job date",
        "job dt",
        "job card date",
        "job card open date",
        "jc date",
        "opened",
        "created on",
        "service entry",
        "open date time",
    ),
    (VISIT, "delivery_date"): (
        "delivery date",
        "ro close date",
        "ro closed date",
        "ro closed dates",
        "ro completion date",
        "ro completion dates",
        "repair order closed date",
        "completion date",
        "out date",
        "invoiced date",
        "invoice date",
        "invoice dt",
        "bill date",
        "serviced date",
    ),
    (VISIT, "odometer_reading"): (
        "odometer",
        "odometer reading",
        "odometer in",
        "odometer reading in",
        "odometer reading kms",
        "odometer mileage in kms",
        "mileage",
        "mileage in",
        "kms in",
        "km in",
        "km",
        "kms",
        "kilometer",
        "kilometers",
        "current km",
        "recorded km",
    ),
    (VISIT, "dealer_name"): (
        "dealer name",
        "dealer",
        "service dealer name",
        "service dealaer name",
        "serv dealer name",
        "servicing dealer",
        "servicing dealer name",
        "workshop name",
        "service center",
        "service centre",
        "dealership name",
        "franchise name",
        "serviced at dealer",
    ),
    (VISIT, "dealer_code"): (
        "dealer code",
        "dealer no",
        "service dealer",
        "service dealer code",
        "outlet id",
        "dealer sap code",
        "workshop id",
        "service center no",
        "branch code",
    ),
    (VISIT, "dealer_city"): (
        "dealer city",
        "workshop city",
        "service location",
        "service dealer location",
        "dealer location",
        "branch region",
    ),
    (VISIT, "service_advisor"): (
        "sa",
        "sa name",
        "service advisor",
        "service advisor name",
        "service advisors sa",
        "service consultant",
        "service supervisor",
        "service supervisor name",
        "svc adv",
    ),
    (VISIT, "customer_complaint"): (
        "customer voice",
        "customer concern",
        "customer complaint",
        "customer complaints",
        "reported symptom",
        "problem statement",
        "driver remark",
        "customer request",
        "customer verbatim",
        "cust demand",
        "complaints recorded",
        "demanded repair",
        "customer voice complaints recorded",
    ),
    (VISIT, "next_service_due_date"): (
        "next service due date",
        "next service date",
        "recommended visit date",
        "service reminder",
    ),
    (VISIT, "service_package"): (
        "service package",
        "service schedule",
        "maintenance package",
        "service coupon",
        "free service type",
    ),
    (VISIT, "service_number"): (
        "service number",
        "service sequence",
        "free service no",
        "free service number",
        "service count",
    ),
    (VISIT, "total_parts_amount"): (
        "total parts amount",
        "total part amount",
        "total parts amt",
        "parts amount",
        "part amount",
        "parts amt",
        "part amt",
        "item amount",
        "parts subtotal",
        "material cost",
        "gross spare amt",
    ),
    (VISIT, "total_labor_amount"): (
        "total labor amount",
        "total labour amount",
        "total lab amt",
        "labor amount",
        "labour amount",
        "labour cost",
        "labor cost",
        "lab amt",
        "labor subtotal",
        "work charge",
        "total service charge",
    ),
    (VISIT, "discount_amount"): ("discount", "discount amount", "total discount"),
    (VISIT, "total_invoice_amount"): (
        "total invoice amount",
        "grand total",
        "bill value",
        "total paid",
        "net payable",
        "total bill amount",
        "total amount",
        "total amt",
        "amount",
        "total service amount",
        "invoice amount",
        "bill amount",
    ),
    (VISIT, "tax_amount"): (
        "tax amount",
        "taxes",
        "tax",
        "sales tax",
        "total government levies",
        "total tax",
    ),
    # --- tax components (summed when no total tax column) -------------------------------------------
    (TAX, "gst_total"): ("gst total", "total gst", "gst"),
    (TAX, "vat"): ("vat",),
    (TAX, "service_tax"): ("service tax",),
    (TAX, "cgst"): ("cgst",),
    (TAX, "sgst"): ("sgst",),
    (TAX, "igst"): ("igst",),
    (TAX, "utgst"): ("utgst",),
    # --- lines ---------------------------------------------------------------------------------------
    (LINE, "operation_code"): (
        "labor code",
        "labour code",
        "labor no",
        "labour no",
        "op code",
        "labor codes",
        "operation code",
        "operation labor code",
        "flat rate op",
        "flat rate code",
        "job code",
    ),
    (LINE, "operation_description"): (
        "labor description",
        "labour description",
        "description of labor",
        "labor operations",
        "labour operations",
        "operation name",
        "work carried out",
        "repair details",
        "job description",
        "job descriptions",
        "labour job work done",
        "labor",
    ),
    (LINE, "labor_hours"): (
        "labor hours",
        "labour hours",
        "standard hours",
        "labor units",
        "flat rate units",
        "op hours",
        "hours billed",
    ),
    (LINE, "part_number"): (
        "part no",
        "part number",
        "part numbers",
        "parts number",
        "material no",
        "item code",
        "spare id",
        "key part numbers used",
    ),
    (LINE, "part_description"): (
        "part description",
        "parts description",
        "parts description summary",
        "part name",
        "part name description",
        "item name",
        "material description",
        "spare name",
        "parts issued",
    ),
    (LINE, "part_quantity"): (
        "qty",
        "quantity",
        "qty issued",
        "part quantity",
        "part issue quantity",
        "billed qty",
        "units",
    ),
    (LINE, "part_unit_price"): (
        "unit price",
        "part mrp",
        "mrp",
        "base rate",
        "base price",
        "list price",
        "unit cost",
    ),
    (LINE, "line_type"): ("p l", "lab part", "item classification", "item type", "line type"),
    (LINE, "description"): ("description", "item description", "repair description"),
    (LINE, "amount"): ("p l amount", "line amount", "item total", "net amount"),
    # --- hints for the classifier (not contract fields) ---------------------------------------------
    (HINT, "service_category"): (
        "service type",
        "ro type",
        "ro types",
        "ro sub type",
        "order type",
        "visit nature",
        "maintenance type",
        "job classification",
        "repair type",
        "repair category",
        "work type",
        "history type",
        "service visit type",
        "job nature",
        "issue type",
    ),
    (HINT, "billing"): (
        "bill type",
        "billing type",
        "claim type",
        "settlement type",
        "warranty status",
        "bill to",
        "bill to customer type",
        "job nature bill category",
        "warranty claim info",
    ),
    (HINT, "warranty_parts_amount"): ("warranty items", "warranty item"),
    (HINT, "warranty_labor_amount"): ("warranty labor", "warranty labour"),
    # --- never copied --------------------------------------------------------------------------------
    (IGNORE, "contact"): (
        "e mail id",
        "email",
        "email id",
        "customer email",
        "phone",
        "phone no",
        "mobile",
        "mobile no",
        "customer phone no",
        "contact info",
        "contact",
        "address",
        "customer address",
        "pin code",
        "alternate contact number",
        "alternate address",
    ),
}

ROLES: dict[str, tuple[str, str]] = {}
for _role, _labels in _LABELS.items():
    for _label in _labels:
        ROLES.setdefault(re.sub(r"[^a-z0-9]+", " ", _label.lower()).strip(), _role)

_ROLES_JOINED = {key.replace(" ", ""): role for key, role in ROLES.items()}

# Visit-identifying roles: a sheet without one of these is not a service-history table.
VISIT_KEYS = {"repair_order_number", "invoice_number", "service_date"}

# World manufacturer identifiers (VIN positions 1-3, ISO 3780) for makes sold in India; used only when the
# sheet has no make column.
WMI_MAKES = {
    "WAU": "Audi",
    "WUA": "Audi",
    "WBA": "BMW",
    "WBS": "BMW",
    "WDD": "Mercedes-Benz",
    "WDB": "Mercedes-Benz",
    "WDC": "Mercedes-Benz",
    "W1K": "Mercedes-Benz",
    "W1N": "Mercedes-Benz",
    "TMB": "Skoda",
    "YV1": "Volvo",
    "SAL": "Land Rover",
    "SAJ": "Jaguar",
    "MA3": "Maruti Suzuki",
    "MAL": "Hyundai",
    "MAT": "Tata Motors",
    "MA1": "Mahindra",
    "MAK": "Honda",
    "MBJ": "Toyota",
    "MZB": "Kia",
    "LC0": "BYD",  # Fix 6 (test findings D4)
    # Accuracy-speed plan D2/B10: the makers of the other test files, so their VIN names the make and the
    # documents' format brand.
    "YV4": "Volvo",
    "LVY": "Volvo",
    "MZ7": "MG",
    "MEE": "Renault",
    "MDH": "Nissan",
    "MAJ": "Ford",
    "MCA": "Jeep",
    "M3G": "Isuzu",
    "MZZ": "Citroën",  # Stellantis India (eC3: citroen.pdf)
    "MBH": "Maruti Suzuki",
    "WMW": "MINI",
    "WVW": "Volkswagen",
    "WVG": "Volkswagen",
    "WP0": "Porsche",
    "WP1": "Porsche",
}
# Fix 6 (test findings D4): codes two makes share; the brand or model name decides, else the VIN names none.
WMI_SHARED: dict[str, tuple[str, ...]] = {"MEX": ("Volkswagen", "Skoda")}  # Skoda Auto Volkswagen India
MODEL_NAMES: dict[str, tuple[str, ...]] = {
    "Volkswagen": ("polo", "vento", "ameo", "virtus", "taigun", "tiguan", "t-roc", "jetta", "passat"),
    "Skoda": ("rapid", "slavia", "kushaq", "kylaq", "octavia", "superb", "kodiaq", "laura", "fabia", "yeti"),
}
# Model-year letters at VIN position 10 (ISO 3779), for makes known to print them there; other makes in India
# (Maruti Suzuki, Tata, Mahindra, ...) use their own codes, so their year is not read from the VIN.
VIN_YEAR_WMIS = frozenset({"MEX", "LC0", "WAU", "WUA", "TMB"})
_YEAR_CODES = "ABCDEFGHJKLMNPRSTVWXY123456789"


def vin_make(vin: str | None, *names: str | None) -> str | None:
    """The make a VIN's manufacturer code names; for a shared code, the one ``names`` (brand, model) name."""
    wmi = re.sub(r"\W", "", vin or "").upper()[:3]
    if make := WMI_MAKES.get(wmi):
        return make
    text = " ".join(n for n in names if n).lower()
    named = [
        make
        for make in WMI_SHARED.get(wmi, ())
        if make.lower() in text
        or any(re.search(rf"\b{re.escape(m)}\b", text) for m in MODEL_NAMES.get(make, ()))
    ]
    return named[0] if len(named) == 1 else None


def vin_model_year(vin: str | None, latest: int) -> int | None:
    """The model year at VIN position 10 for ``VIN_YEAR_WMIS`` makes: the latest year of its 30-year cycle
    that is not after ``latest`` (next year, for a car sold before its model year)."""
    text = re.sub(r"\W", "", vin or "").upper()
    if len(text) != 17 or text[:3] not in VIN_YEAR_WMIS or text[9] not in _YEAR_CODES:
        return None
    year = 1980 + _YEAR_CODES.index(text[9])
    while year + 30 <= latest:
        year += 30
    return year if year <= latest else None


def normalise_header(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", text.lower()).strip()


def role_of(header: str) -> tuple[str, str] | None:
    key = normalise_header(header)
    # F1: Docling breaks words in narrow PDF header cells ("Descripti on", "Technicia n Name").
    return ROLES.get(key) or _ROLES_JOINED.get(key.replace(" ", ""))


# Step T4: the fields a model may map an unknown column to, as "role.field" (the column map's own targets,
# so a mapped column is read exactly like a known one). "none" means the column is left unmapped.
TARGETS: tuple[str, ...] = tuple(f"{role}.{name}" for role, name in _LABELS)
NO_TARGET = "none"


def parse_target(target: str) -> tuple[str, str] | None:
    """``"visit.odometer_reading"`` -> ``("visit", "odometer_reading")``; None for anything not in TARGETS."""
    if target not in TARGETS:
        return None
    role, name = target.split(".", 1)
    return role, name


def target_examples(target: str, limit: int = 4) -> tuple[str, ...]:
    found = parse_target(target)
    return _LABELS[found][:limit] if found else ()
