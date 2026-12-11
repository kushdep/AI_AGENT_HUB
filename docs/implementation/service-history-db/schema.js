// MongoDB schema for the service-history backend: collections, $jsonSchema validators and indexes.
//
// This file is the single source of truth. data-dictionary.md and the ER diagram are generated from it
// (generate_docs.py), so edit fields here and regenerate.
//
// Field names are the canonical names from the "Parameters - Data Dictionry" sheet of the Service History
// data workbook. Fields the Vahan Service History report template needs but the dictionary lacks keep the
// names the AI service (vehicle-service-history workflow) already returns.
//
// Apply (idempotent: creates missing collections, updates validators, creates missing indexes):
//   mongosh "mongodb://localhost:27017/<db>" docs/implementation/service-history-db/schema.js
// Export as JSON for the doc generator:
//   node docs/implementation/service-history-db/schema.js

// --- fixed value lists ------------------------------------------------------------------------------
// Report template values (taxonomy.py in the AI service; the workflow returns exactly these).
const SERVICE_TYPES = ["Regular Service", "Free Service", "Major Repair", "Accident Repair", "Other"];
const SETTLEMENT_TYPES = ["Customer Paid", "Insurance Claim", "Free", "Warranty"];
const ACTIONS = ["Replaced", "Repaired", "Paint Work", "Inspected"];
const VIEWS = ["front", "rear", "left", "right", "top"];
const COMPONENTS = [
  "Engine Oil", "Oil Filter", "Air Filter", "Cabin / AC Filter", "Fuel Filter", "Spark Plugs",
  "Brake Pads", "Brake Shoes", "Brake Discs / Drums", "Brake Fluid", "Coolant", "Battery", "Tyres",
  "Wheel Alignment & Balancing", "Clutch", "Transmission / Gear Oil", "Suspension", "Steering",
  "AC System", "Wiper Blades", "Lights & Bulbs", "Electrical", "Timing Belt / Chain", "Drive Belt",
  "Exhaust", "Engine", "Body Panel", "Glass", "Washing & Cleaning", "Other",
];
const BODY_PANELS = [
  "Front Bumper", "Front Grille", "Headlamp LH", "Headlamp RH", "Fog Lamp LH", "Fog Lamp RH",
  "Windshield", "Rear Bumper", "Tailgate / Boot Lid", "Tail Lamp LH", "Tail Lamp RH", "Rear Windshield",
  "Front Fender LH", "Front Door LH", "Rear Door LH", "Quarter Panel LH", "ORVM LH", "Running Board LH",
  "Front Fender RH", "Front Door RH", "Rear Door RH", "Quarter Panel RH", "ORVM RH", "Running Board RH",
  "Bonnet", "Roof", "Sunroof",
];
// Data dictionary values.
const FUEL_TYPES = ["PETROL", "DIESEL", "CNG", "HYBRID", "BEV", "PHEV"];
const SERVICE_CATEGORIES = [
  "PERIODIC_MAINTENANCE", "RUNNING_REPAIR", "ACCIDENTAL_BODYWORK", "WARRANTY_REPAIR",
  "CAMPAIGN_RECALL", "PRE_DELIVERY_INSPECTION",
];
const SETTLEMENT_CATEGORIES = [
  "CUSTOMER_PAID", "OEM_WARRANTY", "EXTENDED_WARRANTY", "INSURANCE_CLAIM", "SERVICE_PACKAGE_AMC", "GOODWILL",
];
const QC_STATUSES = ["PASSED", "REJECTED", "WAIVED", "NOT_APPLICABLE"];
const PART_CATEGORIES = [
  "ENGINE", "TRANSMISSION", "BRAKES", "SUSPENSION", "ELECTRICAL", "HVAC", "BODY_TRIM",
  "FLUIDS_LUBRICANTS", "FILTERS", "TYRES_WHEELS",
];
// Where a value or record came from: a dealer service document, OEM / partner data, the Vahan/RTO record, a
// person, or a backend calculation. The report's Source column prints service_record as "Service Record".
const ORIGINS = ["service_record", "oem_data", "vahan", "manual", "derived"];
// Side or end of the car for a component that is not a body panel, e.g. Brake Pads (Front), Headlamp (LH).
const POSITIONS = ["Front", "Rear", "LH", "RH", "Front LH", "Front RH", "Rear LH", "Rear RH"];
const DOCUMENT_STATUSES = ["uploaded", "processing", "extracted", "needs_review", "stored", "failed"];
const SEVERITIES = ["error", "warning", "info"];

// --- type helpers ---------------------------------------------------------------------------------
// Every field is wrapped in f(schema, description, spec, from):
//   spec: where the field is defined ("Dictionary T1|T2|T3", "Template", "System")
//   from: who writes it ("AI", "Vahan", "Backend", "Manual", "Upload")
// x_spec / x_from are stripped before the validator reaches MongoDB (it rejects unknown keywords).
const f = (schema, description, spec, from) => ({ ...schema, description, x_spec: spec, x_from: from });
const opt = (bsonType, extra = {}) => ({ bsonType: [bsonType, "null"].flat(), ...extra });
const text = (maxLength, extra = {}) => opt("string", { maxLength, ...extra });
const oneOf = (values) => ({ bsonType: ["string", "null"], enum: [...values, null] });
const money = opt(["decimal", "double", "int", "long"], { minimum: 0 }); // write Decimal128
const decimal = (min, max) => opt(["decimal", "double", "int", "long"], { minimum: min, maximum: max });
const date = opt("date");
const count = (min, max) => opt(["int", "long"], { minimum: min, maximum: max });
const ref = opt("objectId");

const common = {
  tenant_id: f({ bsonType: "string" }, "Customer organisation that owns the record; every query filters on it.", "System", "Backend"),
  created_at: f({ bsonType: "date" }, "When the document was inserted (UTC).", "System", "Backend"),
  updated_at: f({ bsonType: "date" }, "When the document last changed (UTC).", "System", "Backend"),
};

const source = f(
  {
    bsonType: "object",
    properties: {
      document_id: f(ref, "source_documents._id of the uploaded file.", "System", "Backend"),
      document_name: f(text(255), "File name as uploaded, e.g. Audi.xlsx.", "System", "AI"),
      page: f(count(1, 10000), "Page of a PDF or scan; null for spreadsheets.", "System", "AI"),
      source_type: f(oneOf(ORIGINS), "Kind of source, printed in the report's Source column (service_record → \"Service Record\").", "Template", "Backend"),
    },
  },
  "Where this record was read from (the template's Source column).",
  "Template",
  "AI",
);

// --- vehicles ---------------------------------------------------------------------------------------
const vehicles = {
  bsonType: "object",
  description: "One car. Identified by VIN, else by registration number.",
  required: ["tenant_id", "created_at", "updated_at"],
  anyOf: [{ required: ["vin"] }, { required: ["registration_number"] }],
  properties: {
    tenant_id: common.tenant_id,
    vin: f(text(17, { pattern: "^[A-HJ-NPR-Z0-9]{17}$" }), "17-character VIN / chassis number, upper case; ISO 3779 (no I, O or Q).", "Dictionary T1", "AI"),
    registration_number: f(text(15), "Number plate without spaces, upper case, e.g. TN10AP9988.", "Dictionary T1", "AI / Vahan"),
    make: f(text(30), "Manufacturer, e.g. Audi. Taken from the VIN prefix when the file has no make column.", "Dictionary T1", "AI"),
    model: f(text(50), "Model line, e.g. Q3.", "Dictionary T1", "AI"),
    variant: f(text(50), "Trim / variant, e.g. Audi Q3 quattro 35 TDI.", "Dictionary T2", "AI"),
    model_year: f(count(1980, 2100), "Manufacture or model year (template: Manufacture Year).", "Dictionary T1", "AI / Vahan"),
    engine_number: f(text(30), "Engine serial number.", "Dictionary T2", "AI / Vahan"),
    fuel_type: f(oneOf(FUEL_TYPES), "Fuel / powertrain.", "Dictionary T1", "AI / Vahan"),
    body_type: f(text(30), "e.g. SUV, Sedan.", "Template", "Vahan"),
    transmission: f(text(30), "e.g. Manual, Automatic.", "Template", "Vahan"),
    engine_capacity_cc: f(count(0, 20000), "Engine displacement in cc.", "Template", "Vahan"),
    seating_capacity: f(count(1, 100), "Number of seats.", "Template", "Vahan"),
    color: f(text(30), "Body colour.", "Template", "Vahan"),
    vehicle_category: f(text(40), "e.g. Private Vehicle, Commercial Vehicle.", "Template", "Vahan"),
    registration_country: f(text(3, { pattern: "^[A-Z]{3}$" }), "ISO 3166 alpha-3 country of registration, e.g. IND (the flag on page 1).", "Template", "Backend / Vahan"),
    registration_date: f(date, "Date of first registration.", "Template", "Vahan"),
    original_delivery_date: f(date, "Date the new car was handed to its first owner (Audi: Delivery Date (Nadcon)). Fallback for registration date and manufacture year.", "System", "AI"),
    registration_state: f(text(40), "State of registration, e.g. MH.", "Template", "Vahan"),
    rto: f(text(60), "Registering RTO, e.g. Pune RTO.", "Template", "Vahan"),
    rc_status: f(text(30), "RC status, e.g. Active.", "Template", "Vahan"),
    customer_name: f(text(80), "Current owner. Personal data: mask in public reports (A**** S****).", "Dictionary T2", "AI / Vahan"),
    ownership_sequence: f(count(1, 20), "Owner number, 1 = first owner (template: Number of Owners).", "Dictionary T3", "Vahan"),
    ownership_type: f(text(30), "e.g. Individual, Company.", "Template", "Vahan"),
    financer_name: f(text(100), "Hypothecation / financer, e.g. HDFC Bank.", "Template", "Vahan"),
    financing_status: f(text(30), "e.g. Active, Closed.", "Template", "Vahan"),
    loan_type: f(text(30), "Type of vehicle loan.", "Template", "Vahan"),
    selling_dealer_name: f(text(100), "Dealer that sold the new car (Citroën: Selling Dealer).", "System", "AI"),
    selling_dealer_city: f(text(60), "Selling dealer's city or location.", "System", "AI"),
    warranty_start_date: f(date, "Maker's basic warranty start, as the dealer file prints it.", "System", "AI"),
    warranty_end_date: f(date, "Maker's basic warranty end; the report shows Active or Expired on its date.", "System", "AI"),
    extended_warranty_start_date: f(date, "Extended warranty start.", "System", "AI"),
    extended_warranty_end_date: f(date, "Extended warranty end.", "System", "AI"),
    rsa_start_date: f(date, "Road-side assistance plan start.", "System", "AI"),
    rsa_end_date: f(date, "Road-side assistance plan end.", "System", "AI"),
    field_origins: f(
      { bsonType: "object", additionalProperties: { enum: ORIGINS } },
      "Who set each field, e.g. {fuel_type: \"service_record\", rc_status: \"vahan\"}. Vahan wins for registration, ownership and finance.",
      "System",
      "Backend",
    ),
    vahan_fetched_at: f(date, "When the Vahan/RTO record was last fetched.", "System", "Backend"),
    created_at: common.created_at,
    updated_at: common.updated_at,
  },
};

// --- service_visits (lines embedded) -------------------------------------------------------------------
const line = {
  bsonType: "object",
  description: "One labour operation or one part on a visit (embedded in service_visits.lines).",
  properties: {
    line_type: f(oneOf(["labour", "part", "other"]), "Labour operation, part, or another charge.", "Template", "AI"),
    operation_code: f(text(30), "OEM flat-rate labour code.", "Dictionary T2", "AI"),
    operation_description: f(text(255), "Labour operation as written, e.g. Battery removed+reinstalled.", "Dictionary T1", "AI"),
    labor_hours: f(decimal(0, 99.99), "Billed labour hours / flat-rate units.", "Dictionary T2", "AI"),
    part_number: f(text(40), "OEM part number.", "Dictionary T1", "AI"),
    part_description: f(text(200), "Part name as written, e.g. AIR FILTER.", "Dictionary T1", "AI"),
    part_quantity: f(decimal(0, 9999.99), "Quantity; fractional for fluids (litres).", "Dictionary T1", "AI"),
    part_unit_price: f(money, "Price per unit, INR.", "Dictionary T2", "AI"),
    part_category: f(oneOf(PART_CATEGORIES), "Dictionary's coarse system group.", "Dictionary T2", "Backend"),
    is_oem_genuine: f(opt("bool"), "Genuine OEM part (true at authorised dealers unless stated).", "Dictionary T2", "AI"),
    amount: f(money, "Line amount, INR.", "Template", "AI"),
    billing_type: f(oneOf(SETTLEMENT_TYPES), "Who paid this line (Citroën: Issue Type), when the record prints it per line.", "System", "AI"),
    component: f(oneOf(COMPONENTS), "Component worked on (template component register).", "Template", "AI"),
    position: f(oneOf(POSITIONS), "Side or end for a non-body component, e.g. Front for \"Brake Pads (Front)\". Body work uses body_panel.", "Template", "AI"),
    action: f(oneOf(ACTIONS), "What was done to the component.", "Template", "AI"),
    body_panel: f(oneOf(BODY_PANELS), "Outside body panel, only for body or paint work.", "Template", "AI"),
    view: f(oneOf(VIEWS), "Report view the panel is drawn on; follows from body_panel.", "Template", "AI"),
    source,
  },
};

const extra = {
  bsonType: "object",
  description: "An OEM column with no standard field (embedded in service_visits.extras).",
  required: ["name"],
  properties: {
    name: f({ bsonType: "string" }, "Column label as printed, e.g. Mileage Out.", "System", "AI"),
    value: f({ bsonType: ["string", "double", "int", "long", "decimal", "bool", "date", "null"] }, "Value as read.", "System", "AI"),
  },
};

const serviceVisits = {
  bsonType: "object",
  description: "One workshop visit: one repair order and/or invoice.",
  required: ["tenant_id", "vehicle_id", "event_key", "created_at", "updated_at"],
  properties: {
    tenant_id: common.tenant_id,
    vehicle_id: f({ bsonType: "objectId" }, "vehicles._id.", "System", "Backend"),
    event_key: f({ bsonType: "string", maxLength: 200 }, "Rulebook DP-03 event key: dealer (code, else name) + RO, else dealer + date + odometer. Unique per vehicle; a re-upload of the same visit replaces it (DP-38).", "System", "Backend"),
    repair_order_number: f(text(30), "RO / job card number.", "Dictionary T1", "AI"),
    service_date: f(date, "Day the car came in (RO creation date). Timeline sort key.", "Dictionary T1", "AI"),
    delivery_date: f(date, "Day the car was handed back / invoiced; >= service_date.", "Dictionary T2", "AI"),
    odometer_reading: f(count(0, 1000000), "Kilometres at check-in; should not decrease between visits.", "Dictionary T1", "AI"),
    service_type: f(oneOf(SERVICE_TYPES), "Visit type the report prints (template legend).", "Template", "AI"),
    service_category: f(oneOf(SERVICE_CATEGORIES), "Visit type in dictionary values; derived from service_type and oem_service_type.", "Dictionary T1", "Backend"),
    oem_service_type: f(text(60), "The dealer's own visit type, e.g. Routine Repair, PDI.", "System", "AI"),
    service_package: f(text(60), "Scheduled service the visit was, as written, e.g. 3rd Service, 1st Free Service, 30,000 km service.", "Template", "AI"),
    service_number: f(count(1, 100), "Number of that scheduled service (3 for \"3RD SERVICE\"); compared with service_schedules.", "Template", "AI"),
    service_advisor: f(text(50), "Service advisor name. Personal data.", "Dictionary T3", "AI"),
    customer_complaint: f(text(1000), "Customer's concern as written.", "Dictionary T2", "AI"),
    key_work: f({ bsonType: "array", maxItems: 3, items: { bsonType: "string", maxLength: 120 } }, "Up to three short phrases for the main work, most important first.", "Template", "AI"),
    dealer_code: f(text(20), "Dealer / workshop code.", "Dictionary T2", "AI"),
    dealer_name: f(text(100), "Dealer / workshop name (template: Service Centre).", "Dictionary T1", "AI"),
    dealer_city: f(text(50), "Workshop city.", "Dictionary T2", "AI"),
    technician_id: f(text(30), "Technician or bay identifier.", "Dictionary T3", "AI"),
    technician_notes: f(text(1500), "Diagnosis / cause and correction notes.", "Dictionary T2", "AI"),
    qc_status: f(oneOf(QC_STATUSES), "Final inspection result.", "Dictionary T3", "AI"),
    invoice_number: f(text(40), "Tax invoice number.", "Dictionary T1", "AI"),
    total_parts_amount: f(money, "Parts subtotal, INR.", "Dictionary T1", "AI"),
    total_labor_amount: f(money, "Labour subtotal, INR.", "Dictionary T1", "AI"),
    discount_amount: f(money, "Discount given, INR.", "Template", "AI"),
    tax_amount: f(money, "All taxes (GST / VAT / service tax), INR.", "Dictionary T2", "AI"),
    total_invoice_amount: f(money, "Final bill incl. tax, INR (template: Amount).", "Dictionary T1", "AI"),
    currency: f({ bsonType: ["string", "null"], enum: ["INR", null] }, "Currency of all amounts.", "System", "Backend"),
    settlement_type: f(oneOf(SETTLEMENT_TYPES), "Who paid, as the report prints it (template: Billing Type).", "Template", "AI"),
    settlement_category: f(oneOf(SETTLEMENT_CATEGORIES), "Who paid, in dictionary values.", "Dictionary T1", "Backend"),
    warranty_parts_amount: f(money, "Parts amount covered by warranty, INR.", "System", "AI"),
    warranty_labor_amount: f(money, "Labour amount covered by warranty, INR.", "System", "AI"),
    battery_state_of_health: f(decimal(0, 100), "Battery health % measured at the visit.", "Dictionary T2", "AI"),
    diagnostic_trouble_codes: f(opt("array", { items: { bsonType: "string", pattern: "^[PCBU][0-9A-F]{4}$" } }), "OBD fault codes read at the visit, e.g. P0301.", "Dictionary T2", "AI"),
    ecu_software_version: f(text(40), "ECU / firmware version after the visit.", "Dictionary T3", "AI"),
    next_service_due_date: f(date, "Next service date the dealer recommended.", "Dictionary T1", "AI"),
    lines: f({ bsonType: "array", items: line }, "Labour and part lines (see service_visits.lines[]).", "Dictionary", "AI"),
    extras: f({ bsonType: "array", items: extra }, "OEM-specific values with no standard field.", "System", "AI"),
    sources: f({ bsonType: "array", items: source }, "Every document this visit was read from (a visit can be merged from an invoice and a job card).", "Template", "AI"),
    created_at: common.created_at,
    updated_at: common.updated_at,
  },
};

// --- source_documents -------------------------------------------------------------------------------
const reviewItem = {
  bsonType: "object",
  description: "A check the AI service flagged for a person (embedded in source_documents.review).",
  required: ["severity", "code", "message"],
  properties: {
    severity: f({ bsonType: "string", enum: SEVERITIES }, "error blocks the report; warning and info do not.", "System", "AI"),
    code: f({ bsonType: "string" }, "Check code, e.g. ODOMETER_DECREASE, BILL_TOTAL_MISMATCH.", "System", "AI"),
    path: f({ bsonType: "string" }, "Field the check is about, e.g. service_visits[3].odometer_reading.", "System", "AI"),
    message: f({ bsonType: "string" }, "Plain-language explanation.", "System", "AI"),
    resolved: f({ bsonType: "bool" }, "A reviewer accepted or fixed it.", "System", "Manual"),
    resolved_by: f(text(80), "User who resolved it.", "System", "Manual"),
  },
};

const sourceDocuments = {
  bsonType: "object",
  description: "One uploaded file and what the AI service made of it.",
  required: ["tenant_id", "file_name", "status", "uploaded_at"],
  properties: {
    tenant_id: common.tenant_id,
    vehicle_id: f(ref, "vehicles._id, set once the extraction names the vehicle.", "System", "Backend"),
    file_name: f(text(255), "Original file name.", "System", "Upload"),
    content_type: f(text(100), "MIME type.", "System", "Upload"),
    size_bytes: f(count(0, 1e10), "File size.", "System", "Upload"),
    storage_key: f(text(500), "Object-store path of the original file.", "System", "Backend"),
    sha256: f(text(64), "Content hash; the same file is not processed twice.", "System", "Backend"),
    status: f({ bsonType: "string", enum: DOCUMENT_STATUSES }, "uploaded → processing → extracted → stored | needs_review | failed.", "System", "Backend"),
    kind: f(text(20), "Detected type: xlsx, csv, pdf, jpg …", "System", "AI"),
    ai_request_id: f(text(64), "AI service request id, for support.", "System", "Backend"),
    ai_workflow: f(text(80), "AI workflow used, e.g. vehicle-service-history.", "System", "Backend"),
    visits_found: f(count(0, 100000), "Visits the AI service returned for this file.", "System", "Backend"),
    review: f({ bsonType: "array", items: reviewItem }, "Checks to look at (see source_documents.review[]).", "System", "AI"),
    error: f(opt("object"), "{code, message} when status is failed.", "System", "Backend"),
    uploaded_at: f({ bsonType: "date" }, "Upload time (UTC).", "System", "Backend"),
    processed_at: f(date, "When the AI result was stored.", "System", "Backend"),
  },
};

// --- vehicle_reports --------------------------------------------------------------------------------
const metricResult = {
  bsonType: "object",
  description: "One rulebook metric (DP-34): value, numerator / denominator, status and why.",
  required: ["rule", "status"],
  properties: {
    rule: f({ bsonType: "string" }, "Rulebook rule id, e.g. DM-012.", "System", "Backend"),
    key: f({ bsonType: "string" }, "Readable name, e.g. cost_per_km.", "System", "Backend"),
    value: f({}, "The result: a number, text, list or object; null when not ok.", "Template", "Backend"),
    unit: f(text(20), "e.g. km, days, INR, INR/km.", "System", "Backend"),
    numerator: f({}, "What was divided, when the metric is a ratio.", "System", "Backend"),
    denominator: f({}, "What it was divided by.", "System", "Backend"),
    status: f({ bsonType: "string", enum: ["ok", "partial", "unavailable", "not_scorable"] }, "partial prints a partial tag; unavailable and not_scorable print the reason (DP-35).", "System", "Backend"),
    reason: f(text(500), "Why the metric is not ok.", "System", "Backend"),
  },
};

const vehicleReports = {
  bsonType: "object",
  description: "One generated report: a frozen snapshot of everything it prints (rulebook DP-28, DP-32). A recalculation makes a new report; an old one is never rewritten.",
  required: ["tenant_id", "report_id", "vehicle_id", "metrics", "rule_version", "generated_at"],
  properties: {
    tenant_id: common.tenant_id,
    report_id: f({ bsonType: "string", pattern: "^VHP-[0-9]{8}-[0-9]{3,}$" }, "Printed Report ID, VHP-YYYYMMDD-NNN.", "Template", "Backend"),
    vehicle_id: f({ bsonType: "objectId" }, "vehicles._id.", "System", "Backend"),
    visit_ids: f({ bsonType: "array", items: { bsonType: "objectId" } }, "service_visits._id values the report was built from.", "System", "Backend"),
    status: f({ bsonType: "string", enum: ["ok", "needs_review"] }, "needs_review when a critical warning was raised (DEC-23: the report is still produced).", "System", "Backend"),
    vehicle: f({ bsonType: "object" }, "The vehicle as printed on page 1, frozen with the report.", "Template", "Backend"),
    metrics: f({ bsonType: "object", additionalProperties: metricResult }, "Every rulebook metric by rule id, e.g. {\"DM-012\": {value: 2.01, unit: \"INR/km\", status: \"ok\"}}.", "Template", "Backend"),
    coverage: f({ bsonType: "object" }, "DP-31 counts: events with date / km / cost / parts / labour, unclassified, invalid pairs.", "System", "Backend"),
    warnings: f({ bsonType: "array", items: { bsonType: "object" } }, "{code, severity, message, event_ids} raised while calculating.", "System", "Backend"),
    rule_version: f({ bsonType: "string" }, "Rulebook version, e.g. SHMS-1.1.", "System", "Backend"),
    config_version: f(text(40), "Configuration Master version used (CFG values).", "System", "Backend"),
    cutoff: f(date, "Report data cutoff (SC-17).", "System", "Backend"),
    generated_at: f({ bsonType: "date" }, "Generation time (UTC).", "System", "Backend"),
  },
};

const counters = {
  bsonType: "object",
  description: "Sequence numbers, e.g. the NNN of the day's Report IDs.",
  required: ["_id", "seq"],
  properties: {
    _id: f({ bsonType: "string" }, "Counter name, e.g. VHP-20261205.", "System", "Backend"),
    seq: f({ bsonType: ["int", "long"], minimum: 0 }, "Last number handed out.", "System", "Backend"),
  },
};

// --- service_schedules ------------------------------------------------------------------------------
const serviceSchedules = {
  bsonType: "object",
  description: "OEM maintenance interval per make / model / fuel; reference data for maintenance consistency.",
  required: ["make", "interval_km", "interval_months"],
  properties: {
    make: f({ bsonType: "string" }, "Manufacturer, as in vehicles.make.", "System", "Manual"),
    model: f(text(50), "Model; null = every model of the make.", "System", "Manual"),
    fuel_type: f(oneOf(FUEL_TYPES), "Fuel; null = every fuel.", "System", "Manual"),
    interval_km: f({ bsonType: ["int", "long"], minimum: 1 }, "Service every N km.", "System", "Manual"),
    interval_months: f({ bsonType: ["int", "long"], minimum: 1 }, "…or every N months, whichever first.", "System", "Manual"),
    free_services: f(count(0, 20), "How many early services are free.", "System", "Manual"),
    source_note: f(text(300), "Where the schedule came from (owner's manual, OEM site).", "System", "Manual"),
  },
};

// --- collections and indexes ------------------------------------------------------------------------
const collections = {
  vehicles: {
    schema: vehicles,
    indexes: [
      [{ tenant_id: 1, vin: 1 }, { unique: true, name: "vin_unique", partialFilterExpression: { vin: { $type: "string" } } }],
      [{ tenant_id: 1, registration_number: 1 }, { name: "registration" }],
    ],
  },
  service_visits: {
    schema: serviceVisits,
    indexes: [
      [{ vehicle_id: 1, service_date: -1 }, { name: "timeline" }],
      [
        { tenant_id: 1, vehicle_id: 1, event_key: 1 },
        { unique: true, name: "event_unique" },
      ],
      [{ vehicle_id: 1, "lines.component": 1 }, { name: "components" }],
      [{ vehicle_id: 1, "lines.body_panel": 1 }, { name: "body_panels" }],
    ],
  },
  source_documents: {
    schema: sourceDocuments,
    indexes: [
      [{ tenant_id: 1, vehicle_id: 1, uploaded_at: -1 }, { name: "by_vehicle" }],
      [{ tenant_id: 1, sha256: 1 }, { name: "by_hash" }],
      [{ status: 1, uploaded_at: 1 }, { name: "by_status" }],
    ],
  },
  vehicle_reports: {
    schema: vehicleReports,
    indexes: [
      [{ report_id: 1 }, { unique: true, name: "report_id_unique" }],
      [{ tenant_id: 1, vehicle_id: 1, generated_at: -1 }, { name: "by_vehicle" }],
    ],
  },
  service_schedules: {
    schema: serviceSchedules,
    indexes: [[{ make: 1, model: 1, fuel_type: 1 }, { unique: true, name: "schedule_unique" }]],
  },
  counters: { schema: counters, indexes: [] },
};

// Remove the doc-only x_* keys MongoDB would reject.
const forMongo = (value) => {
  if (Array.isArray(value)) return value.map(forMongo);
  if (value === null || typeof value !== "object") return value;
  return Object.fromEntries(
    Object.entries(value).filter(([key]) => !key.startsWith("x_")).map(([key, v]) => [key, forMongo(v)]),
  );
};

if (typeof db === "undefined") {
  // Run with node: print the annotated schema for generate_docs.py.
  console.log(JSON.stringify(collections, null, 1));
} else {
  const existing = new Set(db.getCollectionNames());
  for (const [name, { schema, indexes }] of Object.entries(collections)) {
    const options = { validator: { $jsonSchema: forMongo(schema) }, validationLevel: "moderate", validationAction: "error" };
    if (existing.has(name)) db.runCommand({ collMod: name, ...options });
    else db.createCollection(name, options);
    for (const [keys, indexOptions] of indexes) db.getCollection(name).createIndex(keys, indexOptions);
    print(`${name}: ready (${indexes.length} indexes)`);
  }
}
