export const title = "Billing dunning cycle across delayed, duplicate, and reordered renewal events";

export const state = (v) => {
  if (!v.hasRow) return "No cycle";
  if (v.state === "recovered") return v.invoice === "in2" ? "Cycle 2 recovered" : "Cycle 1 recovered";
  if (v.invoice === "unknown") return v.floorAt > 0 ? "Status-only (floored)" : "Status-only (unfloored)";
  return v.invoice === "in1" ? "Cycle 1 open" : "Cycle 2 open";
};

export const group = (v) => {
  if (!v.hasRow) return "start";
  if (v.state === "recovered") return "recovered";
  return v.invoice === "unknown" ? "status_only" : "open";
};

export const colors = {
  start: "blue",
  status_only: "yellow",
  open: "orange",
  recovered: "teal",
};

export const step = (action) => {
  switch (action) {
    case "FailIn1Early":
    case "FailIn1AtPaidSec":
      return "cycle 1 failure arrives";
    case "PayIn1":
      return "cycle 1 payment arrives";
    case "StatusOnlyC2":
      return "cycle 2 past_due opens status-only";
    case "FailIn2":
      return "cycle 2 failure arrives";
    case "PayIn2":
      return "cycle 2 payment arrives";
    case "ReplayWebhook":
    case "Done":
      return null;
    default:
      return action;
  }
};
