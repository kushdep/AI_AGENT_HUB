// Aggregation pipelines behind each page of the Vahan Service History report template (MongoDB 8.0).
//
// Each function takes (tenantId, vehicleId) and returns a pipeline for db.service_visits.aggregate().
// Explained page by page in report-queries.md. Load it in mongosh before using it:
//   mongosh "mongodb://localhost:27017/<db>" docs/implementation/service-history-db/report-queries.js --shell
//   > db.service_visits.aggregate(reportQueries.summary("acme", ObjectId("…"))).toArray()
//
// Null-safe comparisons use {$gt: [x, null]}: it is true for any real value and false for null or a missing
// field (BSON orders missing < null < numbers, strings, dates).

const REPAIR_TYPES = ["Major Repair", "Accident Repair"];
const ROUTINE_TYPES = ["Regular Service", "Free Service"];
const INTERVENTIONS = ["Replaced", "Repaired", "Paint Work"];
const NOT_A_COMPONENT = [null, "Washing & Cleaning", "Other"];

const has = (field) => ({ $gt: [field, null] });
const forVehicle = (tenantId, vehicleId) => ({ $match: { tenant_id: tenantId, vehicle_id: vehicleId } });

// Each visit with the previous visit's date and odometer (by service date).
const withPrevious = {
  $setWindowFields: {
    sortBy: { service_date: 1 },
    output: {
      prev_date: { $shift: { output: "$service_date", by: -1 } },
      prev_km: { $shift: { output: "$odometer_reading", by: -1 } },
    },
  },
};

// One row per (visit, component, body panel, position) the visit worked on: the component register (page 4 B).
// Position keeps "Brake Pads (Front)" and "Brake Pads (Rear)" apart.
const interventionRows = [
  { $unwind: "$lines" },
  { $match: { "lines.action": { $in: INTERVENTIONS }, "lines.component": { $nin: NOT_A_COMPONENT } } },
  {
    $group: {
      _id: {
        visit: "$_id",
        component: "$lines.component",
        body_panel: { $ifNull: ["$lines.body_panel", null] },
        position: { $ifNull: ["$lines.position", null] },
      },
      action: { $max: "$lines.action" }, // "Replaced" > "Repaired" > "Paint Work"
      service_date: { $first: "$service_date" },
      odometer_reading: { $first: "$odometer_reading" },
      service_type: { $first: "$service_type" },
      settlement_type: { $first: "$settlement_type" },
      dealer_name: { $first: "$dealer_name" },
      parts_amount: { $sum: { $cond: [{ $eq: ["$lines.line_type", "part"] }, "$lines.amount", 0] } },
      labour_amount: { $sum: { $cond: [{ $eq: ["$lines.line_type", "labour"] }, "$lines.amount", 0] } },
      line_amounts: { $sum: { $cond: [has("$lines.amount"), 1, 0] } }, // 0 → print "—"
      visit_total: { $first: "$total_invoice_amount" },
      sources: { $first: "$sources" },
    },
  },
];

const reportQueries = {
  // Page 2: Service Overview, Additional Service Metrics, Service Types (by count).
  summary: (tenantId, vehicleId) => [
    forVehicle(tenantId, vehicleId),
    withPrevious,
    {
      $facet: {
        totals: [
          {
            $group: {
              _id: null,
              total_services: { $sum: 1 },
              first_date: { $min: "$service_date" },
              latest_date: { $max: "$service_date" },
              first_odometer: { $min: "$odometer_reading" },
              latest_odometer: { $max: "$odometer_reading" },
              average_service_interval_km: {
                $avg: {
                  $cond: [
                    { $and: [has("$prev_km"), has("$odometer_reading")] },
                    { $subtract: ["$odometer_reading", "$prev_km"] },
                    null,
                  ],
                },
              },
              average_service_interval_days: {
                $avg: {
                  $cond: [
                    { $and: [has("$prev_date"), has("$service_date")] },
                    { $dateDiff: { startDate: "$prev_date", endDate: "$service_date", unit: "day" } },
                    null,
                  ],
                },
              },
              total_service_cost: { $sum: "$total_invoice_amount" },
              centres: { $addToSet: "$dealer_name" },
            },
          },
          {
            $project: {
              _id: 0,
              total_services: 1,
              first_date: 1,
              latest_date: 1,
              first_odometer: 1,
              latest_odometer: 1,
              average_service_interval_km: { $round: ["$average_service_interval_km", 0] },
              average_service_interval_days: { $round: ["$average_service_interval_days", 0] },
              history_span_days: { $dateDiff: { startDate: "$first_date", endDate: "$latest_date", unit: "day" } },
              total_distance_km: { $subtract: ["$latest_odometer", "$first_odometer"] },
              total_service_cost: 1,
              average_service_cost: { $round: [{ $divide: ["$total_service_cost", "$total_services"] }, 2] },
              cost_per_km: {
                $cond: [
                  { $gt: [{ $subtract: ["$latest_odometer", "$first_odometer"] }, 0] },
                  { $round: [{ $divide: ["$total_service_cost", { $subtract: ["$latest_odometer", "$first_odometer"] }] }, 2] },
                  null,
                ],
              },
              distinct_service_centres: { $size: { $filter: { input: "$centres", cond: has("$$this") } } },
            },
          },
        ],
        services_by_type: [
          { $group: { _id: { $ifNull: ["$service_type", "Unclassified"] }, count: { $sum: 1 } } },
          { $sort: { count: -1 } },
        ],
        replaced: [
          { $unwind: "$lines" },
          { $match: { "lines.action": "Replaced" } },
          {
            $group: {
              _id: null,
              total_parts_replaced: { $sum: { $cond: [{ $eq: ["$lines.line_type", "part"] }, 1, 0] } },
              components: { $addToSet: "$lines.component" },
            },
          },
          {
            $project: {
              _id: 0,
              total_parts_replaced: 1,
              unique_components_replaced: {
                $size: { $filter: { input: "$components", cond: { $not: [{ $in: ["$$this", NOT_A_COMPONENT] }] } } },
              },
            },
          },
        ],
        latest: [
          { $sort: { service_date: -1 } },
          { $limit: 1 },
          { $project: { _id: 0, service_date: 1, odometer_reading: 1, service_type: 1, dealer_name: 1, dealer_city: 1, key_work: 1 } },
        ],
      },
    },
  ],

  // Page 3: Service History Timeline, newest first. "Total Service Cost" = summary.total_service_cost.
  timeline: (tenantId, vehicleId) => [
    forVehicle(tenantId, vehicleId),
    { $sort: { service_date: -1 } },
    {
      $project: {
        year: { $year: "$service_date" },
        service_date: 1,
        odometer_reading: 1,
        service_type: 1,
        key_work: 1,
        dealer_name: 1,
        dealer_city: 1,
        settlement_type: 1,
        total_invoice_amount: 1, // print "—" when null or for Free visits with 0
      },
    },
  ],

  // Page 4 A: Repair Overview.
  repairOverview: (tenantId, vehicleId) => [
    forVehicle(tenantId, vehicleId),
    {
      $facet: {
        events: [
          {
            $group: {
              _id: null,
              total_repair_events: { $sum: { $cond: [{ $in: ["$service_type", REPAIR_TYPES] }, 1, 0] } },
              routine_maintenance_events: { $sum: { $cond: [{ $in: ["$service_type", ROUTINE_TYPES] }, 1, 0] } },
              events_with_parts: { $sum: { $cond: [{ $gt: ["$total_parts_amount", 0] }, 1, 0] } },
              events_with_labour: { $sum: { $cond: [{ $gt: ["$total_labor_amount", 0] }, 1, 0] } },
            },
          },
          { $project: { _id: 0 } },
        ],
        components: [
          ...interventionRows,
          { $group: { _id: "$_id.component" } },
          { $count: "distinct_components_with_intervention" },
        ],
      },
    },
  ],

  // Page 4 B: Component Intervention Register, newest first.
  componentRegister: (tenantId, vehicleId) => [
    forVehicle(tenantId, vehicleId),
    ...interventionRows,
    { $sort: { service_date: -1, "_id.component": 1 } },
  ],

  // Page 4 C: Repeat Repair Patterns: a component (and panel) worked on in two or more visits.
  repeatRepairs: (tenantId, vehicleId) => [
    forVehicle(tenantId, vehicleId),
    ...interventionRows,
    { $sort: { service_date: 1 } },
    {
      $group: {
        _id: { component: "$_id.component", body_panel: "$_id.body_panel", position: "$_id.position" },
        interventions: { $sum: 1 },
        dates: { $push: "$service_date" },
        odometers: { $push: "$odometer_reading" }, // mileage between events = consecutive differences
        actions: { $push: "$action" },
        billing_types: { $addToSet: "$settlement_type" },
      },
    },
    { $match: { interventions: { $gte: 2 } } },
    { $sort: { interventions: -1 } },
  ],

  // Page 4 D: Parts, Labour & Expenditure (repair visits only).
  repairExpenditure: (tenantId, vehicleId) => [
    forVehicle(tenantId, vehicleId),
    { $match: { service_type: { $in: REPAIR_TYPES } } },
    {
      $facet: {
        totals: [
          {
            $group: {
              _id: null,
              repair_events: { $sum: 1 },
              total_expenditure: { $sum: "$total_invoice_amount" },
              parts_cost: { $sum: "$total_parts_amount" },
              labour_cost: { $sum: "$total_labor_amount" },
              average_repair_cost: { $avg: "$total_invoice_amount" },
            },
          },
          { $project: { _id: 0 } },
        ],
        events: [
          { $sort: { total_invoice_amount: -1 } }, // first row = Highest Repair Event
          { $project: { service_date: 1, key_work: 1, total_parts_amount: 1, total_labor_amount: 1, total_invoice_amount: 1 } },
        ],
      },
    },
  ],

  // Page 5: Accident & Body Repair Assessment: panels by view, and one row per body-work entry.
  bodyRepairs: (tenantId, vehicleId) => [
    forVehicle(tenantId, vehicleId),
    { $unwind: "$lines" },
    { $match: { "lines.body_panel": { $ne: null } } },
    {
      $facet: {
        events: [
          {
            $group: {
              _id: { visit: "$_id", body_panel: "$lines.body_panel" },
              view: { $first: "$lines.view" },
              action: { $max: "$lines.action" },
              service_date: { $first: "$service_date" },
              odometer_reading: { $first: "$odometer_reading" },
              dealer_name: { $first: "$dealer_name" },
              dealer_city: { $first: "$dealer_city" },
              settlement_type: { $first: "$settlement_type" },
            },
          },
          { $sort: { service_date: -1 } },
        ],
        by_view: [
          { $group: { _id: "$lines.view", panels: { $addToSet: { panel: "$lines.body_panel", action: "$lines.action" } } } },
        ],
        visits: [{ $group: { _id: "$_id" } }, { $count: "body_repair_events" }],
      },
    },
  ],

  // Page 6 inputs: odometer consistency (readings that went down) and intervals for maintenance consistency.
  healthInputs: (tenantId, vehicleId) => [
    forVehicle(tenantId, vehicleId),
    withPrevious,
    {
      $group: {
        _id: null,
        readings: { $sum: { $cond: [has("$odometer_reading"), 1, 0] } },
        odometer_decreases: {
          $sum: {
            $cond: [
              { $and: [has("$prev_km"), has("$odometer_reading"), { $lt: ["$odometer_reading", "$prev_km"] }] },
              1,
              0,
            ],
          },
        },
        intervals: {
          $push: {
            days: {
              $cond: [
                { $and: [has("$prev_date"), has("$service_date")] },
                { $dateDiff: { startDate: "$prev_date", endDate: "$service_date", unit: "day" } },
                null,
              ],
            },
            km: {
              $cond: [
                { $and: [has("$prev_km"), has("$odometer_reading")] },
                { $subtract: ["$odometer_reading", "$prev_km"] },
                null,
              ],
            },
            service_type: "$service_type",
          },
        },
        repair_events: { $sum: { $cond: [{ $in: ["$service_type", REPAIR_TYPES] }, 1, 0] } },
      },
    },
    { $project: { _id: 0 } },
  ],
};
