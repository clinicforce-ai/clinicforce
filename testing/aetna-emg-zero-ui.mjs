import assert from "node:assert/strict";
import { createRequire } from "node:module";

const require = createRequire(
  new URL("../frontend/package.json", import.meta.url),
);
const { rolldown } = require("rolldown");
const React = require("react");
const { renderToStaticMarkup } = require("react-dom/server");

async function load(path) {
  const bundle = await rolldown({
    input: new URL(path, import.meta.url).pathname,
    plugins: [
      {
        name: "ignore-css",
        load(id) {
          if (id.endsWith(".css"))
            return { code: "export default {}", moduleType: "js" };
        },
      },
    ],
  });
  const compiled = await bundle.generate({ format: "esm" });
  return import(
    `data:text/javascript;base64,${Buffer.from(compiled.output[0].code).toString("base64")}`
  );
}

const { deriveCommercialEstimateView } = await load(
  "../frontend/src/features/commercial-estimate/deriveCommercialEstimateView.ts",
);
const { default: ArrivalAmountSummary } = await load(
  "../frontend/src/features/commercial-estimate/ArrivalAmountSummary.tsx",
);
const { default: CommercialCostBreakdown } = await load(
  "../frontend/src/features/commercial-estimate/CommercialCostBreakdown.tsx",
);
const { nextStep } = await load(
  "../frontend/src/features/commercial-estimate/arrivalNextStep.ts",
);

const result = {
  payer: "Aetna",
  payment_mode: "insurance",
  service_date: "2026-12-01",
  ecw_coverage_active: true,
  eligibility_request_state: "not_requested",
  eligibility_error: "multiple_cards",
  card_check: { status: "multiple_cards" },
  appointment_context: { place_of_service: "11" },
  codes: [
    { code: "95908", units: 1 },
    { code: "95885", units: 1 },
  ],
  identity: {
    status: "review",
    binding: "synthetic-binding",
    match_version: 2,
  },
  benefits: { active: null, network_status: "unknown", source_errors: [] },
  price_range: {
    complete: false,
    mode: "services",
    lines: [
      { code: "95908", units: 1, allowed_cents: null, benefits: {} },
      { code: "95885", units: 1, allowed_cents: null, benefits: {} },
    ],
  },
  collection_guidance: {
    amount_cents: 0,
    status: "zero_advance",
    basis: "claim_after_service",
    reason:
      "Collect $0.00 at check-in under NMCT’s Aetna EMG no-advance rule. The final patient share is not yet calculated.",
    collection_rule: {
      mode: "clinic_zero_arrival_default",
      reference: "NMCT Aetna EMG no-advance rule",
    },
    services: [],
    patient_actions: [],
    assumptions: [],
  },
  encounter_summary: {
    collect_today_cents: 0,
    complete: false,
    estimated_total_patient_min_cents: null,
  },
};
const model = deriveCommercialEstimateView({
  result,
  appointments: [],
  selectedVisit: "",
  busy: null,
  error: null,
  readOnly: true,
  recovering: false,
});
assert.equal(model.supportedAmount, true);
assert.equal(model.amount, "$0.00");
assert.equal(nextStep(model, result).title, "Collect $0 at check-in");
assert.match(
  model.policyStatus,
  /eCW Aetna policy active.*visit benefits unconfirmed/,
);
assert.match(
  model.networkLabel,
  /NMCT participates with Aetna.*member tier unconfirmed/,
);
const arrival = renderToStaticMarkup(
  React.createElement(ArrivalAmountSummary, {
    result,
    model,
    partialCopay: null,
    visibleAmount: true,
  }),
);
const table = renderToStaticMarkup(
  React.createElement(CommercialCostBreakdown, { result, model }),
);
assert.match(arrival, /Amount to collect at visit.*\$0\.00/s);
assert.match(table, /Amount to collect at visit.*\$0\.00/s);
assert.doesNotMatch(
  arrival + table,
  /clinic administrator|No insured amount is ready/i,
);
console.log(
  "Aetna EMG saved view shows a $0 check-in decision with the coverage gap visible",
);
