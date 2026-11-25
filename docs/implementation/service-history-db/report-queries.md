# Report queries

Every number on the Vahan Service History report comes from `service_visits` (plus `vehicles` for page 1).
The pipelines are in [report-queries.js](report-queries.js); this page says which template box each one fills
and the rules behind it. All of them start with `{$match: {tenant_id, vehicle_id}}`, which the `timeline` index
covers.

```js
// mongosh, after loading report-queries.js
const v = db.vehicles.findOne({ tenant_id: "acme", vin: "WAUZDE8U1EY002099" })._id;
db.service_visits.aggregate(reportQueries.summary("acme", v)).toArray();
```

Shared rules:

- A **repair event** is a visit whose `service_type` is Major Repair or Accident Repair; **routine maintenance**
  is Regular or Free Service.
- An **intervention** is a line whose `action` is Replaced, Repaired or Paint Work on a real component (not
  null, Washing & Cleaning or Other). Several lines of one visit on the same component (the labour and the part)
  count as one intervention; its action is the strongest one (Replaced > Repaired > Paint Work).
- Intervals are between consecutive visits in date order; a visit with no date or odometer is skipped for
  that interval, never treated as zero.

## Page 1: Vehicle Overview

`db.vehicles.findOne({tenant_id, _id})`. Print "Not available" for null fields. Mask `customer_name` in
public reports (see [operations.md](operations.md)).

## Page 2: Service Summary — `reportQueries.summary`

| Template box | Result field | Rule |
|---|---|---|
| Total Recorded Services | `totals.total_services` | count of visits |
| First / Latest Recorded Odometer | `totals.first_odometer`, `latest_odometer` | lowest / highest reading |
| Average Service Interval (km) | `totals.average_service_interval_km` | mean km between consecutive readings |
| Service History Span | `totals.history_span_days` | first to latest service date; print as years + months |
| Latest Service Details | `latest[0]` | newest visit: date, odometer, type, centre, key work |
| Average Service Cost | `totals.average_service_cost` | total cost ÷ visits |
| Cost per km | `totals.cost_per_km` | total cost ÷ total distance; null when distance is 0 |
| Total Distance Covered | `totals.total_distance_km` | latest − first odometer |
| Average Time Between Services | `totals.average_service_interval_days` | mean days between consecutive visits |
| Total Parts Replaced | `replaced[0].total_parts_replaced` | part lines with action Replaced |
| Unique Components Replaced | `replaced[0].unique_components_replaced` | distinct components with action Replaced |
| Total Recorded Service Cost | `totals.total_service_cost` | sum of `total_invoice_amount` |
| Distinct Service Centres | `totals.distinct_service_centres` | distinct `dealer_name` |
| Service Types (by count) | `services_by_type` | visits per `service_type`; unclassified visits show as "Unclassified" |

The template groups Accident and Major Repair into one "Accident / Major Repair" count; add the two rows.

## Page 3: Service History Timeline — `reportQueries.timeline`

One row per visit, newest first, grouped by `year`: date, odometer, `service_type`, `key_work` (bullets),
`dealer_name, dealer_city`, `settlement_type` (Billing Type) and `total_invoice_amount` (print "—" when null).
"Total Service Cost" under the table is `summary.totals.total_service_cost`.

## Page 4: Repair & Component Intelligence

**A. Repair Overview — `reportQueries.repairOverview`**: `events[0]` gives Total Repair Events, Routine
Maintenance Events, Events with Parts (`total_parts_amount` > 0) and Events with Labour (`total_labor_amount`
> 0); `components[0].distinct_components_with_intervention` gives Distinct Components.

**B. Component Intervention Register — `reportQueries.componentRegister`**: one row per intervention, newest
first. Columns: component (with `body_panel` when set, e.g. "Body Panel — Front Bumper", or `position`, e.g.
"Brake Pads (Front)"), date, odometer, action, event type (`service_type`), billing type, source
(`sources[].source_type`, printed "Service Record"), and Parts / Labour / Total. Front and rear brake pads are
separate rows, and separate repeat-repair patterns. Parts and
Labour are the sums of that component's line amounts (`parts_amount`, `labour_amount`); when
`line_amounts` is 0 the document had no per-line amounts (Audi.xlsx has none), so print "—" rather than 0.
Do not print the visit total against each component: it would count one bill several times.

**C. Repeat Repair Patterns — `reportQueries.repeatRepairs`**: components with two or more interventions.
`dates` and `odometers` are in date order; Mileage Between Events = differences of consecutive `odometers`;
Actions = `actions` with each date's year; Billing Type = `billing_types` joined with " / ".

**D. Parts, Labour & Expenditure — `reportQueries.repairExpenditure`**: repair visits only. `totals[0]`:
Total Expenditure, Parts Cost, Labour Cost, Average Repair Cost; `events[0]` is the Highest Repair Event; the
`events` list fills the per-event table.

## Page 5: Accident & Body Repair Assessment — `reportQueries.bodyRepairs`

`visits[0].body_repair_events` is the "N accident / body repair events recorded" line. `by_view` lists the
panels to highlight on each of the five views (front, rear, top, left, right); a view with no entry prints
"No recorded damage". `events` fills the event table: date, odometer, panel, action, service centre, billing.

## Pages 6–7: Vehicle Health Score — `reportQueries.healthInputs`

The template weights three dimensions: maintenance consistency 40%, odometer consistency 25%, repair &
component indicators 35%. The pipeline returns the inputs; the scoring rules are backend code with a version
number, and the result is stored in `vehicle_reports.health_score`.

| Dimension | Inputs | Also needs |
|---|---|---|
| Maintenance consistency | `intervals[].days`, `intervals[].km`, `intervals[].service_type`, and each visit's `service_number` | `service_schedules` for the vehicle's make / model / fuel |
| Odometer consistency | `readings`, `odometer_decreases` | — |
| Repair & component indicators | `repair_events`, plus `repeatRepairs` and `bodyRepairs` | — |

Overall = 0.40 × maintenance + 0.25 × odometer + 0.35 × repair, rounded to one decimal. The template's
methodology page says missing records must not by themselves lower the score.

## Generating a report

Run the pipelines, insert one `vehicle_reports` document (`report_id` `VHP-YYYYMMDD-NNN`, `visit_ids` of the
visits used, `summary`, `health_score`, `generated_at`), then render the PDF from that snapshot rather than from
a second live query, so the PDF and the stored numbers always agree.
