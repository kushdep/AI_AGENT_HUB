# Vahan Service History report: field mapping

**Status (2026-11-25):** this is the target the `vehicle-service-history` workflow's output is shaped for.
Contract: `src/agent_hub/workflows/library/vehicle_service_history/models.py`. Workflow:
`config/workflows/vehicle-service-history.yaml`. Template: "Vahan_Service_History_Final" (8 pages).
Names: the "Parameters - Data Dictionry" sheet of the Service History data workbook.

The AI service extracts and classifies. It never computes a total, count, score or pattern: the report
system derives those from `service_visits`, so the printed numbers always agree with the listed records.

## How documents are read

| Upload | Path | Model calls |
|---|---|---|
| Dealer DMS export (XLSX, XLS, CSV) with a service-history header row | `vehicle.read_table` maps columns to the fields below by the data dictionary's label variants plus the raw names in its OEM sheets (`vehicle_service_history/columns.py`) | none for extraction |
| PDF, DOCX, scans, photos, and spreadsheets that are not such a table | `doc.parse` (Docling: page forms, sections), vision for weak pages, then `vehicle.split_visits` (one vehicle per file, else `MULTIPLE_VEHICLES`; one piece per visit per section, or the tables read by code), the `vehicle` step per document and the `visits` model step per piece | one per document header and one per visit piece (none when the tables are read by code), plus one per weak page |

Every visit, from either path, is then classified in small batches (`vehicle.plan_classification`: up to
4 visits and about 48 lines per call, so a call fits an 8k-token local model). The model answers per visit
with `service_type`, `settlement_type`, `key_work` and `components` (each naming the line numbers it
covers); the assembler copies each component's `component`, `action` and `body_panel` onto those lines.

Spreadsheet rules worth knowing:

- One row per visit (Audi, Skoda): labour and part cells are comma-separated lists. A fragment starting in
  lower case continues the previous item ("Brake pads, rear removed+reinstalled"). Codes are attached to
  lines only when the description and code lists are in the same order; exports that sort each list on
  its own (Audi) leave codes off rather than pair them wrongly, and say so in `review` (`TABLE_READ`).
- One row per line (Nissan, MG, Mahindra): rows sharing a repair-order or invoice number are one visit.
- When the amount column equals parts + labour before tax, the tax columns (GST total, else CGST + SGST +
  IGST + UTGST, plus VAT and service tax) are added to give `total_invoice_amount`.
- `make` comes from the VIN's manufacturer code when the sheet has no make column.
- Contact columns (e-mail, phone, address) are never copied. Unknown columns with one value for the whole
  sheet go to `extras`; unknown columns that vary are listed in `review` as not used.

## How to read the tables

| Source | Meaning |
|---|---|
| **E** | Extracted from the documents: spreadsheet columns, or the `visits` model step (null when absent) |
| **C** | Classified by the `classify` step into a fixed list (`taxonomy.py`) |
| **A** | Set by the assembler (`vehicle.assemble_history`) |
| **D** | Derived by the report system from the contract; the formula is given |
| **R** | Report system only (registry lookup, report metadata, scoring rules); not in the AI output |

"Dict" says whether the data dictionary defines the field (✓) or the name comes from the template (T).
`visits` means `service_visits` in every path below.

## Page 1: Vehicle overview, key specifications

| Template field | Contract path | Source | Dict | Notes |
|---|---|---|---|---|
| Make | `vehicle.make` | E | ✓ | |
| Model | `vehicle.model` | E | ✓ | |
| Variant | `vehicle.variant` | E | ✓ | |
| Fuel Type | `vehicle.fuel_type` | E | ✓ | |
| Manufacture Year | `vehicle.model_year` | E | ✓ | integer |
| Engine Number | `vehicle.engine_number` | E | ✓ | |
| Chassis / VIN Number | `vehicle.vin` | E | ✓ | checked: `VIN_INVALID`, `VIN_CHECK_DIGIT` |
| Registration Number (and the plate badge) | `vehicle.registration_number` | E | ✓ | upper-cased; checked: `REGISTRATION_FORMAT` |
| Vehicle category badge ("Private Vehicle") | `vehicle.vehicle_category` | E / R | T | usually from the registry |
| Body Type | `vehicle.body_type` | E / R | T | |
| Transmission | `vehicle.transmission` | E / R | T | |
| Engine Capacity | `vehicle.engine_capacity_cc` | E / R | T | integer cc |
| Seating Capacity | `vehicle.seating_capacity` | E / R | T | |
| Color | `vehicle.color` | E / R | T | |
| Owner Name | `vehicle.customer_name` | E | ✓ | personal data: mask per report policy |
| Number of Owners | `vehicle.ownership_sequence` | E / R | ✓ | |
| Ownership Type | `vehicle.ownership_type` | E / R | T | |
| Financer Name | `vehicle.financer_name` | E / R | T | hypothecation printed on some invoices |
| Financing Status | `vehicle.financing_status` | R | T | |
| Loan Type | `vehicle.loan_type` | R | T | |
| Registration Date | `vehicle.registration_date` | E / R | T | YYYY-MM-DD |
| (fallback for Registration Date) | `vehicle.original_delivery_date` | E | — | new car's handover to its first owner (Audi "Delivery Date (Nadcon)"); YYYY-MM-DD |
| Registration State | `vehicle.registration_state` | E / R | T | the report may also derive it from the plate's state code |
| RTO | `vehicle.rto` | E / R | T | |
| RC Status | `vehicle.rc_status` | R | T | |
| Report ID | — | R | — | |

**E / R:** service documents rarely print these. The extractor returns them when a document does, and
the report system should prefer the registry (Vahan) value and show "Not available" when neither has it.
Where the registry and an extracted value disagree, the registry wins and the mismatch is worth a review
flag.

## Page 2: Service summary

| Template field | Source | Derivation from the contract |
|---|---|---|
| Total Recorded Services | D | `len(visits)` |
| First / Latest Recorded Odometer | D | min / max `odometer_reading` over visits whose odometer is not flagged by `ODOMETER_DECREASE` |
| Average Service Interval (km) | D | mean difference between consecutive valid `odometer_reading`s |
| Service History Span | D | latest − earliest `service_date` |
| Latest Service: Date, Odometer, Type | D | last visit (visits are sorted by `service_date`): `service_date`, `odometer_reading`, `service_type` |
| Latest Service: Service Centre | D | `dealer_name`, `dealer_city` |
| Latest Service: Work Performed | D | `key_work` of the last visit |
| Average Service Cost | D | Σ `total_invoice_amount` ÷ number of visits |
| Cost per km | D | Σ `total_invoice_amount` ÷ (latest − first odometer) |
| Total Distance Covered | D | latest − first odometer |
| Average Time Between Services | D | mean days between consecutive `service_date`s |
| Total Parts Replaced | D | count of lines with `action = Replaced` |
| Unique Components Replaced | D | distinct `component` over those lines |
| Total Recorded Service Cost | D | Σ `total_invoice_amount` (free services count as 0) |
| Distinct Service Centres | D | distinct (`dealer_code` or `dealer_name`, `dealer_city`) |
| Service Types (by count) | D | count of visits per `service_type` |

## Page 3: Service history timeline (one row per visit, newest first)

| Column | Contract path | Source |
|---|---|---|
| Date | `visits[].service_date` | E |
| Odometer Reading | `visits[].odometer_reading` | E |
| Service Type | `visits[].service_type` | C: Regular Service, Free Service, Major Repair, Accident Repair, Other |
| Key Work Performed | `visits[].key_work` (up to 3 bullets) | C |
| Service Centre | `visits[].dealer_name` + `dealer_city` | E |
| Billing Type | `visits[].settlement_type` | C: Customer Paid, Insurance Claim, Free, Warranty |
| Amount (₹) | `visits[].total_invoice_amount` | E ("—" when null or free) |
| Total Service Cost | Σ Amount | D |

## Pages 4 and 5: Repair and component intelligence

An **intervention** is a line with `action` in Replaced, Repaired or Paint Work.

| Template field | Source | Derivation |
|---|---|---|
| A. Total Repair Events | D | visits with `service_type` in Major Repair, Accident Repair |
| A. Distinct Components with Intervention | D | distinct `component` over intervention lines |
| A. Routine Maintenance Events | D | visits with `service_type` in Regular Service, Free Service |
| A. Non-routine Repair Events | D | Total Repair Events (same set) |
| A. Events with Parts / Labour Records | D | visits with a `line_type = part` (or `labour`) line, or a non-null `total_parts_amount` (or `total_labor_amount`) |
| B. Component / System | `lines[].component` (C), with `lines[].position` (A) when set: "Brake Pads (Rear)"; the line's own `part_description` / `operation_description` (E) for the finer name ("Front Bumper Assembly") |
| B. Date, Odometer | the visit's `service_date`, `odometer_reading` |
| B. Action | `lines[].action` (C: Replaced, Repaired, Paint Work, Inspected) |
| B. Event Type | the visit's `service_type` |
| B. Billing Type | the visit's `settlement_type` |
| B. Source | `lines[].source.document` (and page) |
| B. Parts / Labour / Total (₹) | the visit's `total_parts_amount`, `total_labor_amount`, `total_invoice_amount`, shown on the visit's first intervention row and "—" on the rest, as the template does |
| C. Repeat Repair Patterns | D | intervention lines grouped by `component`, `position` and (for body work) `body_panel`; a group with 2+ visits is a pattern: count, dates, km between, actions, billing types |
| D. Total Expenditure (Repairs Only), Parts Cost, Labour Cost | D | Σ of the visit totals over repair events |
| D. Average Repair Cost, Highest Repair Event | D | over repair events with a non-null `total_invoice_amount` |
| D. Repair event cost table | D | repair events sorted by `total_invoice_amount` |

## Page 6: Accident and body repair assessment

| Template field | Source | Derivation |
|---|---|---|
| N accident / body repair events | D | visits with `service_type = Accident Repair` or any line with a `body_panel` |
| Front / Rear / Top / Left / Right view | `lines[].view` (A, from `body_panel`) | panels per view with their `action` |
| Events table: Date, Odometer | the visit's `service_date`, `odometer_reading` | |
| Area / Panel | `lines[].body_panel` (C: 27 panels) | |
| Action Recorded | `lines[].action` | |
| Service Centre, Billing Type | the visit's `dealer_name` + `dealer_city`, `settlement_type` | |

## Pages 7 and 8: Vehicle health score and methodology

All **R**. Inputs come from the contract: `service_date`, `odometer_reading`, `service_type`, the
intervention lines (`component`, `action`) and the review codes `ODOMETER_DECREASE` and `DATE_ORDER`
(odometer consistency). "Registration Year" is the year of `vehicle.registration_date`, falling back to
`vehicle.model_year`. The maintenance-consistency dimension needs the OEM service schedule per model,
which no document gives; it is report-side reference data. Each visit's `service_number` (from
`service_package`: 3 for "3rd Service") says which scheduled service to compare it with, and
`vehicle.original_delivery_date` is where the schedule's clock starts.

**Position** (`lines[].position`: Front, Rear, LH, RH or a pair such as Front LH) is read from the line's
own wording ("BRAKE PAD SET REAR", "Wiring Repair Front"); "rear view" mirrors and lines naming both ends
get none. A line naming no side takes the position its visit's other lines on the same component agree on,
so "Brake pads, rear removed" (labour) and "BRK LINING" (part) are one rear-pad intervention. Body work
uses `body_panel`, which already names the side.

**Service package** (`service_package`, `service_number`) comes from a service-package column or the
document when it prints one, else from the classifier when the visit's text names the service ("3rd
Service", "1st Free Service"). `service_number` is read from the name; a distance ("30,000 km Service")
gives none.

## Fields the AI returns that the template does not print

`repair_order_number`, `invoice_number`, `delivery_date`, `dealer_code`, `service_advisor`,
`customer_complaint`, `discount_amount`, `tax_amount`, `next_service_due_date`, line detail
(`operation_code`, `labor_hours`, `part_number`, `part_quantity`, `part_unit_price`, `amount`), `extras`
(OEM-specific labelled values), `review` and `documents`. They are needed to merge visits across
documents, check totals, and to audit each printed value back to its document and page.

## Differences between the data dictionary and the template

1. **Registry fields are not in the dictionary:** body type, transmission, engine capacity, seating,
   colour, registration date, state, RTO, RC status, ownership type and the finance fields. They keep
   template names here; see the E / R note on page 1.
2. **Service type values differ.** The dictionary lists Periodic, Running Repair and Recall; the template
   prints Regular Service, Free Service, Major Repair, Accident Repair and Other. The contract uses the
   template's values because they are what the report prints. A recall is classified as Other.
3. **Action, body panel and key work are template-only.** The dictionary has no repair action, panel or
   summary field.
4. **Discount:** the template does not print it and the dictionary does not define it, but invoices have
   it and the totals check needs it, so `discount_amount` is kept.
5. **The dictionary's "Report PDF Section" column** names sections of a different report layout; this
   mapping follows the Vahan template instead.
6. **Tier counts:** the dictionary's header says 18 / 15 / 9 fields per tier, but its rows give
   21 / 16 / 5. The rows were used.
7. **DMS exports carry more columns** than the dictionary's OEM sheet (the Audi export has Mileage Out,
   Sold Dealer Code, Service Dealer). They arrive in `extras` until the dictionary adds them.

## Checks the assembler adds to `review`

`VIN_INVALID` (error), `VIN_CHECK_DIGIT`, `REGISTRATION_FORMAT`, `MISSING_FIELD`, `DATE_UNREADABLE`,
`DATE_ORDER` (delivery before service, or a date in the future), `BILL_TOTAL_MISMATCH`,
`LINE_TOTAL_MISMATCH`, `ODOMETER_DECREASE`, `VALUE_CONFLICT`, `CLASSIFICATION_INVALID`,
`CLASSIFICATION_LINE_UNKNOWN` and `CLASSIFICATION_LINE_CONFLICT` (the classifier named a line the visit lacks,
or one line under two groups), `SERVICE_NUMBER_INVALID` (a service number outside 1-100, ignored), `NO_LINES`
(info), `DOCUMENT_PARTIAL`, `DOCUMENT_TRUNCATED`, `PAGES_RE_READ` (info), `EXTRACTION_MISSING` and
`NO_SERVICE_VISITS` (errors), `TABLE_READ` (info: how a spreadsheet was read), and the intake items
`UPLOAD_SKIPPED` (warning: an upload that was empty, unsupported or password-protected), `UPLOAD_DUPLICATE` and
`EXTENSION_MISMATCH` (info). Values are never changed by a check; the report decides whether to print a
flagged value.
