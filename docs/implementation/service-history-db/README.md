# Service history database (MongoDB)

The backend database for the Vehicle Service History product: a user uploads a dealer service file (e.g.
Audi.xlsx), the AI service extracts the vehicle and its visits, the backend stores them here, and the Vahan
Service History report (PDF) is filled from these collections.

```
upload ─► source_documents ─► AI service (vehicle-service-history) ─► vehicles + service_visits ─► vehicle_reports ─► PDF
                                                     Vahan/RTO lookup ─┘                          service_schedules ─┘
```

## Documents in this folder

| File | What it is |
|---|---|
| [er-diagram.svg](er-diagram.svg) | ER diagram: collections, embedded documents, every field, relationships |
| [er-diagram.mmd](er-diagram.mmd) | The same diagram as Mermaid (renders on GitHub, GitLab, Notion) |
| [data-dictionary.md](data-dictionary.md) | Every field of every collection: type, required, rules, meaning, where it is defined, who writes it; all indexes and value lists |
| [schema.js](schema.js) | **Source of truth.** mongosh script that creates the collections, validators and indexes |
| [report-queries.md](report-queries.md) / [report-queries.js](report-queries.js) | The aggregation behind each report page |
| [operations.md](operations.md) | Setup, personal data, backups, retention, changing the schema |
| [verify.js](verify.js) | Applies everything to a throwaway database, inserts sample data and checks the rules and queries |
| [generate_docs.py](generate_docs.py) | Regenerates data-dictionary.md and the ER diagram from schema.js |

## Collections

| Collection | One document per | Filled by | Report pages |
|---|---|---|---|
| `vehicles` | car (VIN, else registration number) | AI output `vehicle` + Vahan/RTO lookup | 1, header of 6–7 |
| `service_visits` | workshop visit (repair order / invoice), with its labour and part `lines` embedded | AI output `service_visits` | 2–5 |
| `source_documents` | uploaded file | upload, AI call status, the AI's `review` items | review queue, audit |
| `vehicle_reports` | generated report | backend calculations when the report is generated | 2, 6, 7; Report ID |
| `service_schedules` | make / model / fuel service interval | maintained by hand | 6 (maintenance consistency) |

Relationships (see the ER diagram):

- `vehicles` 1 — N `service_visits` (`vehicle_id`)
- `vehicles` 1 — N `source_documents` (`vehicle_id`, set once a file is matched to a car)
- `vehicles` 1 — N `vehicle_reports` (`vehicle_id`); a report lists the visits it used (`visit_ids`)
- `service_visits` N — N `source_documents` (`sources[].document_id`): a visit can be merged from an invoice and
  a job card, and one file holds many visits
- `service_schedules` is matched to a vehicle by `make` + `model` + `fuel_type`, not by id
- Embedded: `service_visits.lines[]`, `.extras[]`, `.sources[]`; `source_documents.review[]`;
  `vehicle_reports.metrics` (one rulebook result per rule id)

### Why this shape

- **Lines are embedded in visits.** A visit's lines are always read and written together, a visit has at most
  a few dozen (Audi.xlsx: 248 lines over 21 visits, far below the 16 MB document limit), and the component and
  body-panel pages query them through the multikey indexes on `lines.component` and `lines.body_panel`.
- **Dealer fields live on the visit**, not in a dealers collection: a car visits several workshops, and the
  dictionary gives no dealer master to join to. Add a `dealers` collection only if dealer details are managed
  separately.
- **Reports are snapshots.** Totals, averages and the health score are computed by the backend, not the AI
  service. Saving what a report printed means a re-issued or disputed report shows the same numbers after new
  visits arrive.
- **Both sets of type values are kept.** The data dictionary and the report template classify visits
  differently (below), so a visit stores the template value it prints, the dictionary value, and the dealer's
  own word.

## Field names and where they come from

Field names are the canonical names in the "Parameters - Data Dictionry" sheet of *Service History
data_Organized.xlsx*. All 42 dictionary fields are stored. Fields the report template needs but the dictionary
does not define (registration and finance details, the repair classification, key work, discount) use the
names the AI service already returns, so its output is stored without renaming. The data dictionary marks
every field `Dictionary T1/T2/T3`, `Template` or `System`.

| Dictionary fields | Stored at |
|---|---|
| vin, registration_number, make, model, variant, model_year, engine_number, fuel_type, customer_name, ownership_sequence | `vehicles` |
| dealer_code, dealer_name, dealer_city | `service_visits` (per visit) |
| repair_order_number, service_date, delivery_date, odometer_reading, service_advisor, customer_complaint, technician_id, technician_notes, qc_status | `service_visits` |
| service_type, settlement_type | `service_visits.service_category`, `.settlement_category` (dictionary values; see below) |
| invoice_number, total_parts_amount, total_labor_amount, tax_amount, total_invoice_amount, next_service_due_date | `service_visits` |
| battery_state_of_health, diagnostic_trouble_codes, ecu_software_version | `service_visits` (readings taken at a visit) |
| operation_code, operation_description, labor_hours, part_number, part_description, part_quantity, part_unit_price, part_category, is_oem_genuine | `service_visits.lines[]` |

### Fields added for the template that no source defines

| Field | Why the template needs it | Filled from |
|---|---|---|
| `vehicles.registration_country` | the country code next to the plate on page 1 (IND) | backend (IND for Indian plates) or Vahan |
| `vehicles.original_delivery_date` | fallback for Registration Date and Manufacture Year | dealer export (Audi: "Delivery Date (Nadcon)") |
| `service_visits.service_package`, `.service_number` | maintenance consistency compares the 3rd service with the schedule's 3rd service | service record text ("3RD SERVICE") or a Free/Paid Service column |
| `service_visits.lines[].position` | "Brake Pads (Front)", "Left Headlamp" on page 4 | line wording ("Brake pads, rear removed+reinstalled") |
| `sources[].source_type` | the Source column on page 4 | backend, from how the file arrived |

The AI service returns `service_package`, `service_number`, `lines[].position` and
`vehicle.original_delivery_date` (see "Position" and "Service package" in
[vahan-report-field-mapping.md](../vahan-report-field-mapping.md)). Each is null when the documents do not
say it, and the report then falls back (no position in the component name, Registration Date from Vahan
only). `registration_country` and `sources[].source_type` are the backend's to set.

## Service and settlement type: two sets of values

The dictionary cannot express "Free Service", and the template cannot express a recall. The template value is
what the report prints; the dictionary value keeps the finer meaning.

| `service_category` (dictionary) | `service_type` (template) |
|---|---|
| PERIODIC_MAINTENANCE | Regular Service, or Free Service when nothing was charged |
| RUNNING_REPAIR | Major Repair |
| ACCIDENTAL_BODYWORK | Accident Repair |
| WARRANTY_REPAIR | Major Repair (with settlement Warranty) |
| CAMPAIGN_RECALL, PRE_DELIVERY_INSPECTION | Other |

| `settlement_category` (dictionary) | `settlement_type` (template "Billing Type") |
|---|---|
| CUSTOMER_PAID | Customer Paid |
| INSURANCE_CLAIM | Insurance Claim |
| OEM_WARRANTY, EXTENDED_WARRANTY, GOODWILL | Warranty |
| SERVICE_PACKAGE_AMC | Free (prepaid: nothing billed at the visit) |

The AI service returns the template values. The backend fills the dictionary values from them and from
`oem_service_type` (Audi "Maintenance" → PERIODIC_MAINTENANCE, "PDI" → PRE_DELIVERY_INSPECTION).

## Conventions

- `tenant_id` on every document except reference data; every query filters on it first.
- Dates are BSON `Date` in UTC; the AI service returns `YYYY-MM-DD` strings, convert on insert.
- Money is `Decimal128` in INR (`currency: "INR"`). Validators also accept plain numbers so ingestion cannot fail
  on type alone, but write Decimal128: doubles round (0.1 + 0.2 ≠ 0.3).
- Unknown is `null` or absent, never `""`, `"-"` or `0`. The report prints "Not available" for null and "—" for
  a missing amount.
- `vehicles.field_origins` says who set each field, and `sources[].source_type` says what kind of source a
  visit or line came from. Both use `service_record`, `oem_data`, `vahan`, `manual`, `derived`; the report's
  Source column prints `service_record` as "Service Record".
- Validation is `moderate` + `error`: inserts and updates of valid documents are checked; documents that were
  invalid before a rule changed can still be updated and fixed.

## Storing one AI response

The AI service returns `{vehicle, service_visits, extras, review, documents}` for one or more uploaded files.

1. **Before the call**: insert one `source_documents` row per file (`status: "processing"`, `sha256`). If a row
   with the same `tenant_id` + `sha256` is already `stored`, skip the call and reuse it.
2. **Vehicle**: find by `(tenant_id, vin)`, else `(tenant_id, registration_number)`; insert if missing.
   Fill only fields that are null and record `field_origins[field] = "service_record"`. Never overwrite a field
   whose origin is `vahan` or `manual`.
3. **Visits**: upsert each by `(tenant_id, vehicle_id, repair_order_number)`; with no RO number, match on
   `(vehicle_id, service_date, odometer_reading)`. Convert dates and money, copy `lines` as they are, append to
   `sources`, and set `service_category` / `settlement_category`. When a visit already exists, keep non-null
   stored values and fill the gaps (same rule the AI service applies when it merges an invoice and a job card).
4. **Review**: save the response's `review` items on the `source_documents` row. Set `status` to
   `needs_review` if any item is an `error`, else `stored`; set `vehicle_id`, `visits_found`, `processed_at`.
5. **Vahan**: fetch the registration record (if older than the refresh period) and write registration,
   ownership and finance fields with `field_origins[field] = "vahan"`.
6. **Report**: run the [report queries](report-queries.md), insert a `vehicle_reports` snapshot with a new
   `report_id`, render the PDF and save `pdf_storage_key`.

Run steps 2–4 in one transaction so a half-stored response never shows up in a report.

## Example documents (Audi.xlsx, repair order CHE164278)

```js
// vehicles
{
  _id: ObjectId("…"), tenant_id: "acme",
  vin: "WAUZDE8U1EY002099", registration_number: "TN10AP9988",
  make: "Audi", model: "Q3", variant: "Audi Q3 quattro 35 TDI", fuel_type: "DIESEL",
  registration_country: "IND", original_delivery_date: ISODate("2014-05-05"),
  rc_status: null, financer_name: null,                      // filled later from Vahan
  field_origins: { vin: "service_record", make: "derived", fuel_type: "derived" },
  created_at: ISODate("2026-11-26T10:00:00Z"), updated_at: ISODate("2026-11-26T10:00:00Z")
}

// service_visits
{
  _id: ObjectId("…"), tenant_id: "acme", vehicle_id: ObjectId("…"),
  repair_order_number: "CHE164278",
  service_date: ISODate("2016-11-04"), delivery_date: ISODate("2016-11-04"),
  odometer_reading: 19856,
  dealer_name: "AUDI CHENNAI", dealer_code: "30505",
  customer_complaint: "VEHICLE NOT STARTING",
  oem_service_type: "Routine Repair",
  service_type: "Major Repair", service_category: "RUNNING_REPAIR",
  settlement_type: "Customer Paid", settlement_category: "CUSTOMER_PAID",
  key_work: ["Battery replaced"],
  total_parts_amount: NumberDecimal("9590.40"), total_labor_amount: NumberDecimal("3100.00"),
  tax_amount: NumberDecimal("1824.61"), total_invoice_amount: NumberDecimal("14515.01"),
  warranty_parts_amount: NumberDecimal("0"), warranty_labor_amount: NumberDecimal("0"),
  currency: "INR",
  next_service_due_date: ISODate("2017-06-09"),
  lines: [
    { line_type: "labour", operation_description: "Battery removed+reinstalled",
      component: "Battery", action: "Replaced", source: { document_name: "Audi.xlsx" } },
    { line_type: "labour", operation_description: "GFF/Guided functions .",
      component: null, action: null, source: { document_name: "Audi.xlsx", source_type: "service_record" } },
    { line_type: "part", part_description: "BATTERY WITH CHARGE STATE",
      component: "Battery", action: "Replaced", source: { document_name: "Audi.xlsx" } }
  ],
  extras: [{ name: "Mileage Out", value: "19870" }],
  sources: [{ document_id: ObjectId("…"), document_name: "Audi.xlsx", source_type: "service_record" }],
  created_at: ISODate("2026-11-26T10:00:00Z"), updated_at: ISODate("2026-11-26T10:00:00Z")
}
```

## Open items

- `service_schedules` has no data yet; the maintenance-consistency score (40% of the health score) needs it.
- The Vahan/RTO lookup that fills registration, ownership and finance fields is not built.
- The health-score rules themselves ("defined and versioned rules" in the template) are not specified anywhere
  yet; `vehicle_reports.rule_version` and `.config_version` record which rulebook and config produced a report.
