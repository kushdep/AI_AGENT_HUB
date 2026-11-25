# Operations: setup, data protection, backups and schema changes

## Setup

Requirements: MongoDB 8.0 (the queries use `$setWindowFields`, `$shift` and `$dateDiff`, available since 5.0)
running as a replica set, because storing one AI response uses a transaction. The project's local image
`mongodb/mongodb-atlas-local:8.0` is a single-node replica set.

```bash
mongosh "mongodb://localhost:27017/<backend-db>" docs/implementation/service-history-db/schema.js
```

`schema.js` is idempotent: run it again after every change; it updates validators and adds missing indexes.
It never drops an index or a collection: drop removed indexes by hand.

To check a change before applying it anywhere real, run the verification on a throwaway database (it refuses
any database not named `vsh_check*` and drops it at the end):

```bash
mongosh "mongodb://localhost:27017/vsh_check" \
  docs/implementation/service-history-db/schema.js \
  docs/implementation/service-history-db/report-queries.js \
  docs/implementation/service-history-db/verify.js
```

## Changing the schema

1. Edit `schema.js` (fields, value lists, indexes). Every field needs a description, `Defined by` and
   `Written by` (the `f(...)` wrapper).
2. Regenerate the docs: `python3 docs/implementation/service-history-db/generate_docs.py`.
3. Run the verification above and add a check to `verify.js` for any new rule.
4. Apply `schema.js` to each environment.

Rules for safe changes:

- **Adding** an optional field, a value to a list or an index: safe. Build large indexes during low traffic.
- **Making a field required or narrowing a rule**: first find violators with
  `db.<collection>.find({$nor: [{$jsonSchema: <new schema>}]})` and fix them. `moderate` validation leaves
  existing invalid documents alone until they are updated.
- **Renaming** a field: add the new field, backfill with `updateMany` + an aggregation pipeline, switch readers,
  then remove the old field. Never rename in one step.
- **Value lists shared with the AI service** (service type, settlement type, component, action, body panel)
  must change in both places: `taxonomy.py` and the `classify` step in
  `config/workflows/vehicle-service-history.yaml` on the AI side, and `schema.js` here. A value the AI
  returns that the database does not allow fails the insert.

## Personal data

| Data | Where | Handling |
|---|---|---|
| Owner name | `vehicles.customer_name` | Mask in public reports (`Rahul Sharma` → `R**** S*****`), as the dictionary requires. Full value only for the owning tenant's staff. |
| Service advisor, technician | `service_visits.service_advisor`, `technician_id` | Internal; do not print in public reports. |
| Complaint and notes text | `customer_complaint`, `technician_notes` | Can contain phone numbers or names; print only in full reports for the owning tenant. |
| Original uploads | `source_documents.storage_key` (object store) | Can contain phone, email and address columns the AI service does not keep. Encrypt at rest; restrict access. |

The AI service already drops contact columns (phone, email, address) from spreadsheets; do not add fields for
them here.

Access rules: every query filters on `tenant_id`; application users get read/write on these collections only;
report readers get read-only; only an admin role runs `schema.js`.

## Retention

| Collection | Keep |
|---|---|
| `vehicles`, `service_visits` | As long as the tenant's contract; they are the product |
| `source_documents` + original files | Until processed and reviewed, then per the tenant's agreement (suggest 1 year); delete the object-store file together with the row |
| `vehicle_reports` | As long as any issued report may be disputed (suggest 7 years) |

When a tenant leaves, delete by `tenant_id` from every collection and remove their files.

## Backups

Daily snapshot plus point-in-time recovery from the oplog (Atlas does both). Test a restore every quarter by
restoring into a scratch cluster and running the report queries for one vehicle.

## Size and performance

Rough sizing from Audi.xlsx: one visit with ~12 lines is ~5 KB, so a car with 20 visits is ~100 KB and a million
cars ~100 GB of visits. The largest index is `components` (one key per line).

| Query | Index |
|---|---|
| Find a car by VIN or plate | `vin_unique`, `registration` |
| Timeline and every report page | `timeline` (`vehicle_id`, `service_date`) |
| Visit upsert by RO number | `ro_unique` |
| Component / body-panel pages | `components`, `body_panels` |
| Same file uploaded again | `by_hash` |
| Processing queue | `by_status` |
| Find a report by its printed ID | `report_id_unique` |
