export const title = "Three-invoice billing dunning cycle around floor_at and status-only ordering";

export const state = (v) => {
  if (!v.hasRow) return "No cycle";
  if (v.state === "recovered") return `Recovered (${v.invoice})`;
  if (v.invoice === "unknown") return v.floorAt > 0 ? "Status-only (floored)" : "Status-only (unfloored)";
  return `Open (${v.invoice})`;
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
    case "SettledFailZEarly":
    case "SettledFailZSameSec":
    case "UnpaidFailZ":
      return "inZ failure arrives";
    case "SettledReplayZAfterPrune":
    case "UnpaidPayZ":
      return "inZ payment arrives";
    case "SettledStatusOnly":
    case "OrderStatusOnly":
      return "past_due opens status-only";
    case "SettledFailA":
    case "UnpaidFailA":
      return "inA failure arrives";
    case "OrderPayAOlder":
      return "older inA payment arrives";
    case "SettledFailB":
    case "UnpaidFailB":
    case "OrderFailBNewer":
      return "inB failure arrives";
    case "SettledPayB":
    case "OrderPayBNewer":
      return "inB payment arrives";
    case "Done":
      return null;
    default:
      return action;
  }
};
