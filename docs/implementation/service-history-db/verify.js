// Checks schema.js and report-queries.js against a real MongoDB on a throwaway database.
//
// Run all three files in one mongosh session, against a database whose name starts with vsh_check
// (the script refuses any other database and drops it at the end):
//   mongosh "mongodb://localhost:27017/vsh_check" \
//     docs/implementation/service-history-db/schema.js \
//     docs/implementation/service-history-db/report-queries.js \
//     docs/implementation/service-history-db/verify.js
//
// The data is three visits shaped like Audi.xlsx (the third, an accident repair, is made up for the test).

// Own function scope: schema.js and report-queries.js already declare globals such as source and summary.
(() => {
  if (!db.getName().startsWith("vsh_check")) {
    throw new Error(`verify.js only runs on a vsh_check* database, not ${db.getName()}`);
  }

  let failures = 0;
  const num = (value) => (value === null || value === undefined ? value : Number(value.toString()));
  const check = (label, actual, expected) => {
    const ok = JSON.stringify(actual) === JSON.stringify(expected);
    if (!ok) failures += 1;
    print(`${ok ? "ok  " : "FAIL"} ${label}: ${JSON.stringify(actual)}${ok ? "" : ` (expected ${JSON.stringify(expected)})`}`);
  };
  const rejects = (label, insert) => {
    try {
      insert();
      failures += 1;
      print(`FAIL ${label}: was accepted`);
    } catch (error) {
      print(`ok   ${label}: rejected (${error.codeName || error.code})`);
    }
  };

  const T = "acme";
  const now = new Date();
  const source = { document_name: "Audi.xlsx", source_type: "service_record" };

  // --- valid documents are accepted -------------------------------------------------------------------
  const vehicleId = db.vehicles.insertOne({
    tenant_id: T,
    vin: "WAUZDE8U1EY002099",
    registration_number: "TN10AP9988",
    make: "Audi",
    model: "Q3",
    variant: "Audi Q3 quattro 35 TDI",
    fuel_type: "DIESEL",
    registration_country: "IND",
    original_delivery_date: ISODate("2014-05-05"),
    rc_status: null,
    field_origins: { vin: "service_record", make: "derived" },
    created_at: now,
    updated_at: now,
  }).insertedId;

  const visit = (fields, lines) => ({
    tenant_id: T,
    vehicle_id: vehicleId,
    dealer_name: "AUDI CHENNAI",
    dealer_code: "30505",
    currency: "INR",
    key_work: [],
    lines: lines.map((line) => ({ source, ...line })),
    sources: [source],
    created_at: now,
    updated_at: now,
    ...fields,
    event_key: fields.event_key ?? `30505|${fields.repair_order_number ?? ""}`,
  });

  db.service_visits.insertMany([
    visit(
      {
        repair_order_number: "CHE164278",
        service_date: ISODate("2016-11-04"),
        odometer_reading: 19856,
        oem_service_type: "Routine Repair",
        service_type: "Major Repair",
        service_category: "RUNNING_REPAIR",
        settlement_type: "Customer Paid",
        key_work: ["Battery replaced"],
        total_parts_amount: NumberDecimal("9590.40"),
        total_labor_amount: NumberDecimal("3100.00"),
        tax_amount: NumberDecimal("1824.61"),
        total_invoice_amount: NumberDecimal("14515.01"),
      },
      [
        { line_type: "labour", operation_description: "Battery removed+reinstalled", component: "Battery", action: "Replaced" },
        { line_type: "labour", operation_description: "GFF/Guided functions .", component: null, action: null },
        { line_type: "part", part_description: "BATTERY WITH CHARGE STATE", component: "Battery", action: "Replaced" },
      ],
    ),
    visit(
      {
        repair_order_number: "CHE-TEST-2",
        service_date: ISODate("2017-10-13"),
        odometer_reading: 24969,
        oem_service_type: "Maintenance",
        service_package: "3rd Service",
        service_number: 3,
        service_type: "Regular Service",
        settlement_type: "Customer Paid",
        total_parts_amount: NumberDecimal("19474.77"),
        total_labor_amount: NumberDecimal("10500.00"),
        total_invoice_amount: NumberDecimal("36280.97"),
      },
      [
        { line_type: "part", part_description: "EDGE PRO LL3 5W30", component: "Engine Oil", action: "Replaced" },
        { line_type: "part", part_description: "AIR FILTER", component: "Air Filter", action: "Replaced" },
        { line_type: "part", part_description: "SPEED SENSOR", component: "Electrical", action: "Replaced" },
        { line_type: "part", part_description: "BRAKE PAD SET REAR", component: "Brake Pads", position: "Rear", action: "Replaced" },
        { line_type: "labour", operation_description: "Full Body Wash", component: "Washing & Cleaning", action: null },
      ],
    ),
    visit(
      {
        repair_order_number: "CHE-TEST-3",
        service_date: ISODate("2020-08-28"),
        odometer_reading: 35000,
        service_type: "Accident Repair",
        settlement_type: "Insurance Claim",
        total_parts_amount: NumberDecimal("14800"),
        total_labor_amount: NumberDecimal("8000"),
        total_invoice_amount: NumberDecimal("22800"),
      },
      [
        { line_type: "labour", operation_description: "Front bumper repaired", component: "Body Panel", action: "Repaired", body_panel: "Front Bumper", view: "front" },
        { line_type: "part", part_description: "BRK LINING", component: "Brake Pads", position: "Front", action: "Replaced", amount: NumberDecimal("2420") },
        { line_type: "part", part_description: "BATTERY", component: "Battery", action: "Replaced" },
      ],
    ),
  ]);
  print("ok   valid vehicle and 3 visits accepted");

  // --- invalid documents are rejected -----------------------------------------------------------------
  rejects("VIN with the letter I", () =>
    db.vehicles.insertOne({ tenant_id: T, vin: "WAUZDE8U1EY00209I", created_at: now, updated_at: now }));
  rejects("vehicle with neither VIN nor registration", () =>
    db.vehicles.insertOne({ tenant_id: T, make: "Audi", created_at: now, updated_at: now }));
  rejects("same VIN twice for a tenant", () =>
    db.vehicles.insertOne({ tenant_id: T, vin: "WAUZDE8U1EY002099", created_at: now, updated_at: now }));
  rejects("service_type outside the template list", () =>
    db.service_visits.insertOne(visit({ repair_order_number: "X1", service_type: "Tune-up" }, [])));
  rejects("visit without vehicle_id", () =>
    db.service_visits.insertOne({ tenant_id: T, created_at: now, updated_at: now }));
  rejects("same visit (dealer + RO event key) twice for a vehicle", () =>
    db.service_visits.insertOne(visit({ repair_order_number: "CHE164278" }, [])));
  rejects("negative odometer", () =>
    db.service_visits.insertOne(visit({ repair_order_number: "X2", odometer_reading: -5 }, [])));
  rejects("unknown component on a line", () =>
    db.service_visits.insertOne(visit({ repair_order_number: "X3" }, [{ component: "Flux Capacitor" }])));
  rejects("component position outside the list", () =>
    db.service_visits.insertOne(visit({ repair_order_number: "X4" }, [{ component: "Brake Pads", position: "Middle" }])));
  rejects("country not a 3-letter code", () =>
    db.vehicles.insertOne({ tenant_id: T, registration_number: "MH12AB1234", registration_country: "India", created_at: now, updated_at: now }));
  rejects("unknown source type", () =>
    db.service_visits.insertOne(visit({ repair_order_number: "X5", sources: [{ document_name: "a.pdf", source_type: "website" }] }, [])));
  rejects("report id in the wrong format", () =>
    db.vehicle_reports.insertOne({ tenant_id: T, report_id: "R-1", vehicle_id: vehicleId, metrics: {}, rule_version: "SHMS-1.1", generated_at: now }));

  // --- report queries ---------------------------------------------------------------------------------
  const run = (name) => db.service_visits.aggregate(reportQueries[name](T, vehicleId)).toArray();

  const [summary] = run("summary");
  const totals = summary.totals[0];
  check("total_services", totals.total_services, 3);
  check("first / latest odometer", [totals.first_odometer, totals.latest_odometer], [19856, 35000]);
  check("total_distance_km", totals.total_distance_km, 15144);
  check("average_service_interval_km", num(totals.average_service_interval_km), 7572);
  check("history_span_days", totals.history_span_days, 1393);
  check("total_service_cost", num(totals.total_service_cost), 73595.98);
  check("average_service_cost", num(totals.average_service_cost), 24531.99);
  check("cost_per_km", num(totals.cost_per_km), 4.86);
  check("distinct_service_centres", totals.distinct_service_centres, 1);
  check("services_by_type", summary.services_by_type.map((r) => r._id).sort(), ["Accident Repair", "Major Repair", "Regular Service"]);
  check("total_parts_replaced", summary.replaced[0].total_parts_replaced, 7);
  check("unique_components_replaced", summary.replaced[0].unique_components_replaced, 5);
  check("latest service", summary.latest[0].service_type, "Accident Repair");

  const timeline = run("timeline");
  check("timeline newest first", timeline.map((v) => v.odometer_reading), [35000, 24969, 19856]);

  const [overview] = run("repairOverview");
  check("repair / routine events", [overview.events[0].total_repair_events, overview.events[0].routine_maintenance_events], [2, 1]);
  check("distinct components with intervention", overview.components[0].distinct_components_with_intervention, 6);

  const register = run("componentRegister");
  check("register rows", register.length, 8);
  check(
    "front and rear brake pads are separate rows",
    register.filter((r) => r._id.component === "Brake Pads").map((r) => r._id.position).sort(),
    ["Front", "Rear"],
  );
  check("register skips washing and unlabelled lines", register.some((r) => r._id.component === "Washing & Cleaning"), false);

  const repeats = run("repeatRepairs");
  check("repeat repairs", repeats.map((r) => [r._id.component, r.interventions]), [["Battery", 2]]);

  const [spend] = run("repairExpenditure");
  check("repair expenditure", num(spend.totals[0].total_expenditure), 37315.01);
  check("highest repair event first", num(spend.events[0].total_invoice_amount), 22800);

  const [body] = run("bodyRepairs");
  check("body repair events", body.visits[0].body_repair_events, 1);
  check("body panel by view", body.by_view.map((v) => [v._id, v.panels[0].panel]), [["front", "Front Bumper"]]);

  const [health] = run("healthInputs");
  check("odometer decreases", health.odometer_decreases, 0);
  check("intervals", health.intervals.map((i) => i.km), [null, 5113, 10031]);

  print(failures ? `\n${failures} check(s) FAILED` : "\nall checks passed");
  db.dropDatabase();
  print(`dropped ${db.getName()}`);
  if (failures) quit(1);
})();
