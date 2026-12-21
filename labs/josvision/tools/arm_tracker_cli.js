// CLI de paridad: ejecuta el tracker de brazos de bench.js sobre un escenario JSON.
// Uso: node arm_tracker_cli.js < escenario.json  -> {"events":[...]}
const path = require("path");
const B = require(path.resolve(__dirname, "..", "src", "josvision_lab", "labui", "bench.js"));

let raw = "";
process.stdin.on("data", (c) => (raw += c));
process.stdin.on("end", () => {
  let input;
  try {
    input = JSON.parse(raw);
  } catch (e) {
    console.error(JSON.stringify({ ok: false, error: "json invalido: " + e.message }));
    process.exit(2);
  }
  const tracker = B.createArmTracker();
  const events = [];
  for (const item of input.samples || []) {
    let out;
    if (item.tick != null) {
      out = tracker.tick(item.tick);
    } else {
      out = tracker.update(item.pose == null ? null : item.pose, item.t_ms, {
        scene: item.scene || { status: "ok" },
        aspect: typeof item.aspect === "number" ? item.aspect : 1,
      });
    }
    for (const ev of out.events) events.push(ev);
  }
  process.stdout.write(JSON.stringify({ ok: true, events }));
});
