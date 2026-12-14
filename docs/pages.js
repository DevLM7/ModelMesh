const metrics = {
  latency: {field: "p95_ms", format: value => `${value.toFixed(1)} ms`},
  throughput: {field: "requests_per_second", format: value => `${value.toFixed(2)} req/s`},
  cost: {field: "estimated_cost", format: value => `$${value.toFixed(8)}`},
};
const names = {
  "round-robin": "Round robin",
  cheapest: "Least cost",
  fastest: "Lowest latency",
  balanced: "Balanced",
  adaptive: "Adaptive",
};
const select = document.querySelector("#metric");
const chart = document.querySelector("#benchmark-chart");
const context = document.querySelector("#benchmark-context");
const status = document.querySelector("#benchmark-status");

function render(results) {
  const {field, format} = metrics[select.value];
  const values = results.map(result => Number(result[field]));
  const maximum = Math.max(...values);

  const rows = results.map((result, index) => {
    const row = document.createElement("div");
    row.className = "chart-row";
    const label = document.createElement("span");
    label.textContent = names[result.policy] ?? result.policy;
    const meter = document.createElement("meter");
    meter.max = maximum || 1;
    meter.value = values[index];
    meter.setAttribute("aria-hidden", "true");
    const value = document.createElement("output");
    value.textContent = format(values[index]);
    row.append(label, meter, value);
    return row;
  });

  chart.replaceChildren(...rows);
}

async function loadBenchmarks() {
  try {
    const response = await fetch("./benchmark-baselines.json");
    if (!response.ok) throw new Error("Benchmark request failed");
    const report = await response.json();
    render(report.results);
    context.textContent = `${report.configuration.workload} requests per policy · ${report.configuration.concurrency} concurrent requests · recorded mock-provider run`;
    select.addEventListener("change", () => render(report.results));
    select.closest("label").hidden = false;
  } catch {
    status.textContent = "The chart could not load. The recorded results are available in the JSON download.";
    status.hidden = false;
  }
}

loadBenchmarks();
