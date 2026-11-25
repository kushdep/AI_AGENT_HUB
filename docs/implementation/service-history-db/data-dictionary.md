# Data dictionary

Generated from [schema.js](schema.js) by `generate_docs.py`; do not edit by hand.

- **Type**: BSON type; `?` = may be null. Money is `decimal` (write Decimal128, INR).
- **Defined by**: `Dictionary T1/T2/T3` = the field and its tier in the Service History data dictionary;
  `Template` = needed by the Vahan report template only; `System` = bookkeeping.
- **Written by**: `AI` = AI service output; `Vahan` = Vahan/RTO lookup; `Backend` = backend code;
  `Manual` = a person; `Upload` = the upload request.
- Every collection also has `_id` (ObjectId, primary key).

## `vehicles`

One car. Identified by VIN, else by registration number.

| Field | Type | Required | Rules | Description | Defined by | Written by |
|---|---|---|---|---|---|---|
| `tenant_id` | string | yes |  | Customer organisation that owns the record; every query filters on it. | System | Backend |
| `vin` | string? |  | max 17 chars; pattern `^[A-HJ-NPR-Z0-9]{17}$` | 17-character VIN / chassis number, upper case; ISO 3779 (no I, O or Q). | Dictionary T1 | AI |
| `registration_number` | string? |  | max 15 chars | Number plate without spaces, upper case, e.g. TN10AP9988. | Dictionary T1 | AI / Vahan |
| `make` | string? |  | max 30 chars | Manufacturer, e.g. Audi. Taken from the VIN prefix when the file has no make column. | Dictionary T1 | AI |
| `model` | string? |  | max 50 chars | Model line, e.g. Q3. | Dictionary T1 | AI |
| `variant` | string? |  | max 50 chars | Trim / variant, e.g. Audi Q3 quattro 35 TDI. | Dictionary T2 | AI |
| `model_year` | int? |  | 1980–2100 | Manufacture or model year (template: Manufacture Year). | Dictionary T1 | AI / Vahan |
| `engine_number` | string? |  | max 30 chars | Engine serial number. | Dictionary T2 | AI / Vahan |
| `fuel_type` | enum? |  | one of `PETROL`, `DIESEL`, `CNG`, `HYBRID`, `BEV`, `PHEV` | Fuel / powertrain. | Dictionary T1 | AI / Vahan |
| `body_type` | string? |  | max 30 chars | e.g. SUV, Sedan. | Template | Vahan |
| `transmission` | string? |  | max 30 chars | e.g. Manual, Automatic. | Template | Vahan |
| `engine_capacity_cc` | int? |  | 0–20000 | Engine displacement in cc. | Template | Vahan |
| `seating_capacity` | int? |  | 1–100 | Number of seats. | Template | Vahan |
| `color` | string? |  | max 30 chars | Body colour. | Template | Vahan |
| `vehicle_category` | string? |  | max 40 chars | e.g. Private Vehicle, Commercial Vehicle. | Template | Vahan |
| `registration_country` | string? |  | max 3 chars; pattern `^[A-Z]{3}$` | ISO 3166 alpha-3 country of registration, e.g. IND (the flag on page 1). | Template | Backend / Vahan |
| `registration_date` | date? |  |  | Date of first registration. | Template | Vahan |
| `original_delivery_date` | date? |  |  | Date the new car was handed to its first owner (Audi: Delivery Date (Nadcon)). Fallback for registration date and manufacture year. | System | AI |
| `registration_state` | string? |  | max 40 chars | State of registration, e.g. MH. | Template | Vahan |
| `rto` | string? |  | max 60 chars | Registering RTO, e.g. Pune RTO. | Template | Vahan |
| `rc_status` | string? |  | max 30 chars | RC status, e.g. Active. | Template | Vahan |
| `customer_name` | string? |  | max 80 chars | Current owner. Personal data: mask in public reports (A**** S****). | Dictionary T2 | AI / Vahan |
| `ownership_sequence` | int? |  | 1–20 | Owner number, 1 = first owner (template: Number of Owners). | Dictionary T3 | Vahan |
| `ownership_type` | string? |  | max 30 chars | e.g. Individual, Company. | Template | Vahan |
| `financer_name` | string? |  | max 100 chars | Hypothecation / financer, e.g. HDFC Bank. | Template | Vahan |
| `financing_status` | string? |  | max 30 chars | e.g. Active, Closed. | Template | Vahan |
| `loan_type` | string? |  | max 30 chars | Type of vehicle loan. | Template | Vahan |
| `field_origins` | object |  |  | Who set each field, e.g. {fuel_type: "service_record", rc_status: "vahan"}. Vahan wins for registration, ownership and finance. | System | Backend |
| `vahan_fetched_at` | date? |  |  | When the Vahan/RTO record was last fetched. | System | Backend |
| `created_at` | date | yes |  | When the document was inserted (UTC). | System | Backend |
| `updated_at` | date | yes |  | When the document last changed (UTC). | System | Backend |

Indexes:

| Name | Keys | Options |
|---|---|---|
| `vin_unique` | tenant_id ↑, vin ↑ | unique: true, partialFilterExpression: {"vin": {"$type": "string"}} |
| `registration` | tenant_id ↑, registration_number ↑ |  |

## `service_visits`

One workshop visit: one repair order and/or invoice.

| Field | Type | Required | Rules | Description | Defined by | Written by |
|---|---|---|---|---|---|---|
| `tenant_id` | string | yes |  | Customer organisation that owns the record; every query filters on it. | System | Backend |
| `vehicle_id` | objectId | yes |  | vehicles._id. | System | Backend |
| `repair_order_number` | string? |  | max 30 chars | RO / job card number; unique per vehicle. | Dictionary T1 | AI |
| `service_date` | date? |  |  | Day the car came in (RO creation date). Timeline sort key. | Dictionary T1 | AI |
| `delivery_date` | date? |  |  | Day the car was handed back / invoiced; >= service_date. | Dictionary T2 | AI |
| `odometer_reading` | int? |  | 0–1e+06 | Kilometres at check-in; should not decrease between visits. | Dictionary T1 | AI |
| `service_type` | enum? |  | one of `Regular Service`, `Free Service`, `Major Repair`, `Accident Repair`, `Other` | Visit type the report prints (template legend). | Template | AI |
| `service_category` | enum? |  | one of `PERIODIC_MAINTENANCE`, `RUNNING_REPAIR`, `ACCIDENTAL_BODYWORK`, `WARRANTY_REPAIR`, `CAMPAIGN_RECALL`, `PRE_DELIVERY_INSPECTION` | Visit type in dictionary values; derived from service_type and oem_service_type. | Dictionary T1 | Backend |
| `oem_service_type` | string? |  | max 60 chars | The dealer's own visit type, e.g. Routine Repair, PDI. | System | AI |
| `service_package` | string? |  | max 60 chars | Scheduled service the visit was, as written, e.g. 3rd Service, 1st Free Service, 30,000 km service. | Template | AI |
| `service_number` | int? |  | 1–100 | Number of that scheduled service (3 for "3RD SERVICE"); compared with service_schedules. | Template | AI |
| `service_advisor` | string? |  | max 50 chars | Service advisor name. Personal data. | Dictionary T3 | AI |
| `customer_complaint` | string? |  | max 1000 chars | Customer's concern as written. | Dictionary T2 | AI |
| `key_work` | array<string> |  | max 3 items | Up to three short phrases for the main work, most important first. | Template | AI |
| `dealer_code` | string? |  | max 20 chars | Dealer / workshop code. | Dictionary T2 | AI |
| `dealer_name` | string? |  | max 100 chars | Dealer / workshop name (template: Service Centre). | Dictionary T1 | AI |
| `dealer_city` | string? |  | max 50 chars | Workshop city. | Dictionary T2 | AI |
| `technician_id` | string? |  | max 30 chars | Technician or bay identifier. | Dictionary T3 | AI |
| `technician_notes` | string? |  | max 1500 chars | Diagnosis / cause and correction notes. | Dictionary T2 | AI |
| `qc_status` | enum? |  | one of `PASSED`, `REJECTED`, `WAIVED`, `NOT_APPLICABLE` | Final inspection result. | Dictionary T3 | AI |
| `invoice_number` | string? |  | max 40 chars | Tax invoice number. | Dictionary T1 | AI |
| `total_parts_amount` | decimal? |  | ≥ 0 | Parts subtotal, INR. | Dictionary T1 | AI |
| `total_labor_amount` | decimal? |  | ≥ 0 | Labour subtotal, INR. | Dictionary T1 | AI |
| `discount_amount` | decimal? |  | ≥ 0 | Discount given, INR. | Template | AI |
| `tax_amount` | decimal? |  | ≥ 0 | All taxes (GST / VAT / service tax), INR. | Dictionary T2 | AI |
| `total_invoice_amount` | decimal? |  | ≥ 0 | Final bill incl. tax, INR (template: Amount). | Dictionary T1 | AI |
| `currency` | enum? |  | one of `INR` | Currency of all amounts. | System | Backend |
| `settlement_type` | enum? |  | one of `Customer Paid`, `Insurance Claim`, `Free`, `Warranty` | Who paid, as the report prints it (template: Billing Type). | Template | AI |
| `settlement_category` | enum? |  | one of `CUSTOMER_PAID`, `OEM_WARRANTY`, `EXTENDED_WARRANTY`, `INSURANCE_CLAIM`, `SERVICE_PACKAGE_AMC`, `GOODWILL` | Who paid, in dictionary values. | Dictionary T1 | Backend |
| `warranty_parts_amount` | decimal? |  | ≥ 0 | Parts amount covered by warranty, INR. | System | AI |
| `warranty_labor_amount` | decimal? |  | ≥ 0 | Labour amount covered by warranty, INR. | System | AI |
| `battery_state_of_health` | decimal? |  | 0–100 | Battery health % measured at the visit. | Dictionary T2 | AI |
| `diagnostic_trouble_codes` | array<string>? |  |  | OBD fault codes read at the visit, e.g. P0301. | Dictionary T2 | AI |
| `ecu_software_version` | string? |  | max 40 chars | ECU / firmware version after the visit. | Dictionary T3 | AI |
| `next_service_due_date` | date? |  |  | Next service date the dealer recommended. | Dictionary T1 | AI |
| `lines` | array<object> |  |  | Labour and part lines (see service_visits.lines[]). | Dictionary | AI |
| `extras` | array<object> |  |  | OEM-specific values with no standard field. | System | AI |
| `sources` | array<object> |  |  | Every document this visit was read from (a visit can be merged from an invoice and a job card). | Template | AI |
| `created_at` | date | yes |  | When the document was inserted (UTC). | System | Backend |
| `updated_at` | date | yes |  | When the document last changed (UTC). | System | Backend |

### `service_visits.lines[]`

One labour operation or one part on a visit (embedded in service_visits.lines).

| Field | Type | Required | Rules | Description | Defined by | Written by |
|---|---|---|---|---|---|---|
| `line_type` | enum? |  | one of `labour`, `part`, `other` | Labour operation, part, or another charge. | Template | AI |
| `operation_code` | string? |  | max 30 chars | OEM flat-rate labour code. | Dictionary T2 | AI |
| `operation_description` | string? |  | max 255 chars | Labour operation as written, e.g. Battery removed+reinstalled. | Dictionary T1 | AI |
| `labor_hours` | decimal? |  | 0–99.99 | Billed labour hours / flat-rate units. | Dictionary T2 | AI |
| `part_number` | string? |  | max 40 chars | OEM part number. | Dictionary T1 | AI |
| `part_description` | string? |  | max 200 chars | Part name as written, e.g. AIR FILTER. | Dictionary T1 | AI |
| `part_quantity` | decimal? |  | 0–9999.99 | Quantity; fractional for fluids (litres). | Dictionary T1 | AI |
| `part_unit_price` | decimal? |  | ≥ 0 | Price per unit, INR. | Dictionary T2 | AI |
| `part_category` | enum? |  | one of 10 values ([Enums](#enums)) | Dictionary's coarse system group. | Dictionary T2 | Backend |
| `is_oem_genuine` | bool? |  |  | Genuine OEM part (true at authorised dealers unless stated). | Dictionary T2 | AI |
| `amount` | decimal? |  | ≥ 0 | Line amount, INR. | Template | AI |
| `component` | enum? |  | one of 30 values ([Enums](#enums)) | Component worked on (template component register). | Template | AI |
| `position` | enum? |  | one of 8 values ([Enums](#enums)) | Side or end for a non-body component, e.g. Front for "Brake Pads (Front)". Body work uses body_panel. | Template | AI |
| `action` | enum? |  | one of `Replaced`, `Repaired`, `Paint Work`, `Inspected` | What was done to the component. | Template | AI |
| `body_panel` | enum? |  | one of 27 values ([Enums](#enums)) | Outside body panel, only for body or paint work. | Template | AI |
| `view` | enum? |  | one of `front`, `rear`, `left`, `right`, `top` | Report view the panel is drawn on; follows from body_panel. | Template | AI |
| `source` | object |  |  | Where this record was read from (the template's Source column). | Template | AI |

### `service_visits.extras[]`

An OEM column with no standard field (embedded in service_visits.extras).

| Field | Type | Required | Rules | Description | Defined by | Written by |
|---|---|---|---|---|---|---|
| `name` | string | yes |  | Column label as printed, e.g. Mileage Out. | System | AI |
| `value` | mixed? |  |  | Value as read. | System | AI |

### `service_visits.sources[]`

Where this record was read from (the template's Source column).

| Field | Type | Required | Rules | Description | Defined by | Written by |
|---|---|---|---|---|---|---|
| `document_id` | objectId? |  |  | source_documents._id of the uploaded file. | System | Backend |
| `document_name` | string? |  | max 255 chars | File name as uploaded, e.g. Audi.xlsx. | System | AI |
| `page` | int? |  | 1–10000 | Page of a PDF or scan; null for spreadsheets. | System | AI |
| `source_type` | enum? |  | one of `service_record`, `oem_data`, `vahan`, `manual`, `derived` | Kind of source, printed in the report's Source column (service_record → "Service Record"). | Template | Backend |

Indexes:

| Name | Keys | Options |
|---|---|---|
| `timeline` | vehicle_id ↑, service_date ↓ |  |
| `ro_unique` | tenant_id ↑, vehicle_id ↑, repair_order_number ↑ | unique: true, partialFilterExpression: {"repair_order_number": {"$type": "string"}} |
| `components` | vehicle_id ↑, lines.component ↑ |  |
| `body_panels` | vehicle_id ↑, lines.body_panel ↑ |  |

## `source_documents`

One uploaded file and what the AI service made of it.

| Field | Type | Required | Rules | Description | Defined by | Written by |
|---|---|---|---|---|---|---|
| `tenant_id` | string | yes |  | Customer organisation that owns the record; every query filters on it. | System | Backend |
| `vehicle_id` | objectId? |  |  | vehicles._id, set once the extraction names the vehicle. | System | Backend |
| `file_name` | string? | yes | max 255 chars | Original file name. | System | Upload |
| `content_type` | string? |  | max 100 chars | MIME type. | System | Upload |
| `size_bytes` | int? |  | 0–1e+10 | File size. | System | Upload |
| `storage_key` | string? |  | max 500 chars | Object-store path of the original file. | System | Backend |
| `sha256` | string? |  | max 64 chars | Content hash; the same file is not processed twice. | System | Backend |
| `status` | enum | yes | one of `uploaded`, `processing`, `extracted`, `needs_review`, `stored`, `failed` | uploaded → processing → extracted → stored | needs_review | failed. | System | Backend |
| `kind` | string? |  | max 20 chars | Detected type: xlsx, csv, pdf, jpg … | System | AI |
| `ai_request_id` | string? |  | max 64 chars | AI service request id, for support. | System | Backend |
| `ai_workflow` | string? |  | max 80 chars | AI workflow used, e.g. vehicle-service-history. | System | Backend |
| `visits_found` | int? |  | 0–100000 | Visits the AI service returned for this file. | System | Backend |
| `review` | array<object> |  |  | Checks to look at (see source_documents.review[]). | System | AI |
| `error` | object? |  |  | {code, message} when status is failed. | System | Backend |
| `uploaded_at` | date | yes |  | Upload time (UTC). | System | Backend |
| `processed_at` | date? |  |  | When the AI result was stored. | System | Backend |

### `source_documents.review[]`

A check the AI service flagged for a person (embedded in source_documents.review).

| Field | Type | Required | Rules | Description | Defined by | Written by |
|---|---|---|---|---|---|---|
| `severity` | enum | yes | one of `error`, `warning`, `info` | error blocks the report; warning and info do not. | System | AI |
| `code` | string | yes |  | Check code, e.g. ODOMETER_DECREASE, BILL_TOTAL_MISMATCH. | System | AI |
| `path` | string |  |  | Field the check is about, e.g. service_visits[3].odometer_reading. | System | AI |
| `message` | string | yes |  | Plain-language explanation. | System | AI |
| `resolved` | bool |  |  | A reviewer accepted or fixed it. | System | Manual |
| `resolved_by` | string? |  | max 80 chars | User who resolved it. | System | Manual |

Indexes:

| Name | Keys | Options |
|---|---|---|
| `by_vehicle` | tenant_id ↑, vehicle_id ↑, uploaded_at ↓ |  |
| `by_hash` | tenant_id ↑, sha256 ↑ |  |
| `by_status` | status ↑, uploaded_at ↑ |  |

## `vehicle_reports`

One generated report: a frozen snapshot of the numbers it printed.

| Field | Type | Required | Rules | Description | Defined by | Written by |
|---|---|---|---|---|---|---|
| `tenant_id` | string | yes |  | Customer organisation that owns the record; every query filters on it. | System | Backend |
| `report_id` | string | yes | pattern `^VHP-[0-9]{8}-[0-9]{3,}$` | Printed Report ID, VHP-YYYYMMDD-NNN. | Template | Backend |
| `vehicle_id` | objectId | yes |  | vehicles._id. | System | Backend |
| `visit_ids` | array<objectId> |  |  | service_visits._id values the report was built from. | System | Backend |
| `summary` | object |  |  | Page 2 metrics (see vehicle_reports.summary). | Template | Backend |
| `health_score` | object |  |  | Page 6–7 scores (see vehicle_reports.health_score). | Template | Backend |
| `pdf_storage_key` | string? |  | max 500 chars | Object-store path of the rendered PDF. | System | Backend |
| `generated_at` | date | yes |  | Generation time (UTC). | System | Backend |

### `vehicle_reports.summary`

Page 2 metrics (see vehicle_reports.summary).

| Field | Type | Required | Rules | Description | Defined by | Written by |
|---|---|---|---|---|---|---|
| `total_services` | int? |  | 0–100000 | Total Recorded Services. | Template | Backend |
| `first_odometer` | int? |  | 0–1e+06 | First Recorded Odometer. | Template | Backend |
| `latest_odometer` | int? |  | 0–1e+06 | Latest Recorded Odometer. | Template | Backend |
| `average_service_interval_km` | int? |  | 0–1e+06 | Average km between consecutive readings. | Template | Backend |
| `average_service_interval_days` | int? |  | 0–100000 | Average Time Between Services. | Template | Backend |
| `history_span_days` | int? |  | 0–100000 | Service History Span, first to latest date. | Template | Backend |
| `total_distance_km` | int? |  | 0–1e+06 | latest_odometer − first_odometer. | Template | Backend |
| `total_service_cost` | decimal? |  | ≥ 0 | Sum of total_invoice_amount. | Template | Backend |
| `average_service_cost` | decimal? |  | ≥ 0 | total_service_cost ÷ total_services. | Template | Backend |
| `cost_per_km` | decimal? |  | ≥ 0 | total_service_cost ÷ total_distance_km. | Template | Backend |
| `total_parts_replaced` | int? |  | 0–100000 | Lines with action Replaced. | Template | Backend |
| `unique_components_replaced` | int? |  | 0–1000 | Distinct components with action Replaced. | Template | Backend |
| `distinct_service_centres` | int? |  | 0–1000 | Distinct dealer_name values. | Template | Backend |
| `services_by_type` | object |  |  | {"Regular Service": 6, …}. | Template | Backend |

### `vehicle_reports.health_score`

Page 6–7 scores (see vehicle_reports.health_score).

| Field | Type | Required | Rules | Description | Defined by | Written by |
|---|---|---|---|---|---|---|
| `overall` | decimal? |  | 0–100 | 0.40 × maintenance + 0.25 × odometer + 0.35 × repair. | Template | Backend |
| `maintenance_consistency` | decimal? |  | 0–100 | Service intervals vs the OEM schedule (40%). | Template | Backend |
| `odometer_consistency` | decimal? |  | 0–100 | Readings rise with time, no anomalies (25%). | Template | Backend |
| `repair_indicators` | decimal? |  | 0–100 | Nature and frequency of repairs (35%). | Template | Backend |
| `method_version` | string |  |  | Version of the scoring rules used. | Template | Backend |

Indexes:

| Name | Keys | Options |
|---|---|---|
| `report_id_unique` | report_id ↑ | unique: true |
| `by_vehicle` | tenant_id ↑, vehicle_id ↑, generated_at ↓ |  |

## `service_schedules`

OEM maintenance interval per make / model / fuel; reference data for maintenance consistency.

| Field | Type | Required | Rules | Description | Defined by | Written by |
|---|---|---|---|---|---|---|
| `make` | string | yes |  | Manufacturer, as in vehicles.make. | System | Manual |
| `model` | string? |  | max 50 chars | Model; null = every model of the make. | System | Manual |
| `fuel_type` | enum? |  | one of `PETROL`, `DIESEL`, `CNG`, `HYBRID`, `BEV`, `PHEV` | Fuel; null = every fuel. | System | Manual |
| `interval_km` | int | yes | ≥ 1 | Service every N km. | System | Manual |
| `interval_months` | int | yes | ≥ 1 | …or every N months, whichever first. | System | Manual |
| `free_services` | int? |  | 0–20 | How many early services are free. | System | Manual |
| `source_note` | string? |  | max 300 chars | Where the schedule came from (owner's manual, OEM site). | System | Manual |

Indexes:

| Name | Keys | Options |
|---|---|---|
| `schedule_unique` | make ↑, model ↑, fuel_type ↑ | unique: true |

## Enums

Value lists longer than six entries. `null` is always allowed.

**`service_visits.lines[].part_category`**: `ENGINE`, `TRANSMISSION`, `BRAKES`, `SUSPENSION`, `ELECTRICAL`, `HVAC`, `BODY_TRIM`, `FLUIDS_LUBRICANTS`, `FILTERS`, `TYRES_WHEELS`

**`service_visits.lines[].component`**: `Engine Oil`, `Oil Filter`, `Air Filter`, `Cabin / AC Filter`, `Fuel Filter`, `Spark Plugs`, `Brake Pads`, `Brake Shoes`, `Brake Discs / Drums`, `Brake Fluid`, `Coolant`, `Battery`, `Tyres`, `Wheel Alignment & Balancing`, `Clutch`, `Transmission / Gear Oil`, `Suspension`, `Steering`, `AC System`, `Wiper Blades`, `Lights & Bulbs`, `Electrical`, `Timing Belt / Chain`, `Drive Belt`, `Exhaust`, `Engine`, `Body Panel`, `Glass`, `Washing & Cleaning`, `Other`

**`service_visits.lines[].position`**: `Front`, `Rear`, `LH`, `RH`, `Front LH`, `Front RH`, `Rear LH`, `Rear RH`

**`service_visits.lines[].body_panel`**: `Front Bumper`, `Front Grille`, `Headlamp LH`, `Headlamp RH`, `Fog Lamp LH`, `Fog Lamp RH`, `Windshield`, `Rear Bumper`, `Tailgate / Boot Lid`, `Tail Lamp LH`, `Tail Lamp RH`, `Rear Windshield`, `Front Fender LH`, `Front Door LH`, `Rear Door LH`, `Quarter Panel LH`, `ORVM LH`, `Running Board LH`, `Front Fender RH`, `Front Door RH`, `Rear Door RH`, `Quarter Panel RH`, `ORVM RH`, `Running Board RH`, `Bonnet`, `Roof`, `Sunroof`
