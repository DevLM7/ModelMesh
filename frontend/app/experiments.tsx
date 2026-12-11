"use client"
import {Download, FlaskConical} from "lucide-react"
import {Fragment, useState} from "react"
import {Bar, BarChart, CartesianGrid, Legend, ResponsiveContainer, Tooltip, XAxis, YAxis} from "recharts"
import {api, download, errorMessage, label, latency, money, type Explanation, useLoad} from "./lib"
import {Badge, Button, Empty, ErrorBox, Field, Loading, Table} from "./ui"

type Summary = {
  policy: string; requests: number; successes: number; requests_per_second: number | null; p95_ms: number | null;
  p99_ms: number | null; overhead_p95_ms: number | null; ttft_p95_ms: number | null; estimated_cost: string; quality: number | null;
  reported_cost?: string; reserved_cost?: string;
  fallbacks: number; circuit_before_recovery: string; circuit_after_recovery: string; recovery_ms: number | null;
  raw: {index: number; model: string; latency_ms: number; status: string; attempts: Explanation["attempts"]}[];
}
type Experiment = {
  id: string; status: string; created_at: string; error?: string; mode: "mock" | "live";
  report?: {configuration: {recovery: boolean}; method: string; results: Summary[];
    spending?: {limit: string; actual: string; estimated: string; reserved: string; remaining: string}};
}
const strategies = ["round-robin", "cheapest", "fastest", "balanced", "adaptive"]

export function BenchmarksPage({token, failure, admin}: {token: string; failure: boolean; admin: boolean}) {
  const [id, setId] = useState("")
  const [revision, setRevision] = useState(0)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState("")
  const [dataset, setDataset] = useState<unknown[]>([])
  const [live, setLive] = useState(false)
  const list = useLoad<Experiment[]>("/admin/benchmarks", token, revision, 3000)
  const current = useLoad<Experiment>(id ? "/admin/benchmarks/" + id : "", token, 0, 1200)
  const report = current.data?.report
  const jobs = list.data?.filter(job => !failure || job.mode === "mock")
  const active = current.data?.status === "queued" || current.data?.status === "running"
  return <div className="stack">
    {admin && <form className="panel stack" onSubmit={async event => {
      event.preventDefault()
      const values = new FormData(event.currentTarget)
      if (!values.getAll("policy").length) {setError("Select at least one policy."); return}
      setBusy(true)
      setError("")
      try {
        const experiment = await api<Experiment>("/admin/benchmarks", token, {method: "POST", body: JSON.stringify({
          mode: live ? "live" : "mock",
          workload: Number(values.get("workload")), concurrency: Number(values.get("concurrency")), seed: Number(values.get("seed")),
          max_tokens: Number(values.get("max_tokens")),
          policies: values.getAll("policy"), dataset, recovery: failure, stream: values.has("stream"),
          budget: values.get("budget") || undefined,
          ...(live
            ? {models: String(values.get("models")).split(",").map(model => model.trim()).filter(Boolean), project: values.get("project")}
            : {failure: {failure: values.get("failure"), failure_rate: Number(values.get("probability")),
              latency_ms: Number(values.get("latency")), token_delay_ms: Number(values.get("token_delay"))}}),
        })})
        setId(experiment.id)
        setRevision(revision + 1)
      } catch (error) {setError(errorMessage(error))} finally {setBusy(false)}
    }}>
      <div className="panel-heading"><h2>{failure ? "Controlled failure experiment" : "Routing benchmark"}</h2><Badge value={live ? "live" : "mock"}/></div>
      <div className="grid three">
        {!failure && <Field name="Execution target">
          <select value={live ? "live" : "mock"} onChange={event => setLive(event.target.value === "live")}>
            <option value="mock">Isolated mock providers</option><option value="live">Configured providers (may incur charges)</option>
          </select>
        </Field>}
        <Field name="Requests per policy"><input name="workload" type="number" min={2} max={500} required defaultValue={failure ? 8 : 12}/></Field>
        <Field name="Concurrency"><input name="concurrency" type="number" min={1} max={100} required defaultValue={failure ? 1 : 2}/></Field>
        <Field name="Seed"><input name="seed" type="number" required defaultValue={42}/></Field>
        <Field name="Maximum output tokens"><input name="max_tokens" type="number" min={1} max={4096} required defaultValue={64}/></Field>
        {live ? <Fragment key="live">
          <Field name="Live model IDs" hint="Comma-separated IDs from the Models page."><input name="models" type="text" required/></Field>
          <Field name="Billing project"><input name="project" type="text" required defaultValue="default"/></Field>
        </Fragment> : <Fragment key="mock">
        <Field name="Fast provider failure"><select name="failure">
          {["outage", "rate_limit", "timeout", "network", "upstream", "interrupted", "context", "safety"].map(option => <option value={option} key={option}>{label(option)}</option>)}
        </select></Field>
        <Field name="Failure probability"><input name="probability" type="number" min={0} max={1} step=".05" defaultValue={failure ? 1 : 0}/></Field>
        <Field name="Fast provider latency (ms)"><input name="latency" type="number" min={0} max={60000} defaultValue={15}/></Field>
        <Field name="Stream token delay (ms)"><input name="token_delay" type="number" min={0} max={5000} defaultValue={0}/></Field>
        </Fragment>}
        <Field name={live ? "Total spending limit (USD)" : "Experiment budget (simulated USD)"}
          hint={live ? "Shared across policies and retries. Prompts go to the selected providers." : undefined}>
          <input key={String(live)} name="budget" type="number" min={live ? 0.00000001 : 0} step="any" required={live}/>
        </Field>
        <Field name="Optional dataset" hint="JSON array with prompt and optional expected and evaluation.">
          <input type="file" accept=".json,application/json" onChange={async e => {
            setError(""); setDataset([])
            const file = e.target.files?.[0]
            if (!file) return
            try {
              if (file.size > 1_048_576) throw new Error("Dataset must be under 1 MiB")
              const data = JSON.parse(await file.text())
              if (!Array.isArray(data) || !data.length) throw new Error("Dataset must contain a JSON array of cases")
              setDataset(data)
            } catch (error) {e.target.value = ""; setError(errorMessage(error))}
          }}/></Field>
      </div>
      <div className="checks">{strategies.map(strategy => <label key={strategy}><input name="policy" value={strategy} type="checkbox"
        defaultChecked={!failure || strategy === "fastest"}/>{label(strategy)}</label>)}
        <label><input name="stream" type="checkbox"/> Stream responses</label></div>
      <div><Button type="submit" variant="primary" disabled={busy || active}><FlaskConical size={15}/> {failure ? "Run failure experiment" : "Run benchmark"}</Button></div>
    </form>}
    <ErrorBox message={error || current.error || current.data?.error || list.error}/>
    <section className="panel stack"><h2>Experiment history</h2>
      {list.loading ? <Loading/> : jobs?.length ? <Table headings={["Experiment", "Target", "Submitted", "Status"]}>{jobs.map(row =>
        <tr key={row.id}><td><button className="text-link code" onClick={() => setId(row.id)}>{row.id}</button></td>
          <td><Badge value={row.mode}/></td><td>{new Date(row.created_at).toLocaleString()}</td><td><Badge value={row.status}/></td></tr>
      )}</Table> : <Empty message="No experiments have been run."/>}
    </section>
    {current.loading && <Loading/>}{active && <div className="panel" role="status">
      {current.data?.status === "queued" ? "Queued for a benchmark worker…" : current.data?.mode === "live" ? "Running against configured providers…" : "Running against isolated mock providers…"}
    </div>}
    {report && <section className="panel stack"><header className="panel-heading"><h2>Measured results</h2><div className="toolbar">
      {(["json", "csv"] as const).map(format => <Button key={format} onClick={() => void download("/admin/benchmarks/" + id + "?format=" + format, token, "modelmesh-benchmark." + format).catch(e => setError(errorMessage(e)))}>
        <Download size={14}/> {format.toUpperCase()}</Button>)}</div></header>
      {report.spending && <Table headings={["Spending limit", "Reported spend", "Estimated spend", "Held reservations", "Remaining"]}>
        <tr>{(["limit", "actual", "estimated", "reserved", "remaining"] as const).map(key =>
          <td key={key}>{money(report.spending?.[key])}</td>)}</tr>
      </Table>}
      {report.results.length > 1 && <section className="stack" aria-labelledby="benchmark-latency">
        <h3 id="benchmark-latency">Latency by routing policy</h3>
        <div className="chart" role="img" aria-label="P95 request latency and gateway overhead by policy">
          <ResponsiveContainer>
            <BarChart data={report.results} layout="vertical">
              <CartesianGrid stroke="var(--line)" horizontal={false}/>
              <XAxis type="number" unit=" ms"/>
              <YAxis type="category" dataKey="policy" width={85}/>
              <Tooltip contentStyle={{background: "var(--panel)", border: "1px solid var(--line)"}} formatter={value => latency(Number(value))}/>
              <Legend/>
              <Bar dataKey="p95_ms" name="P95 request latency" fill="var(--accent)"/>
              <Bar dataKey="overhead_p95_ms" name="P95 gateway overhead" fill="var(--green)"/>
            </BarChart>
          </ResponsiveContainer>
        </div>
      </section>}
      <Table headings={["Policy", "Succeeded", "Req/s", "P95", "P99", "P95 overhead", "P95 first token",
        ...(report.spending ? ["Reported cost"] : []), "Estimated cost", "Labeled quality", "Fallbacks",
        ...(report.configuration.recovery ? ["Recovery"] : [])]}>
        {report.results.map(row => <tr key={row.policy}><td>{row.policy}</td><td>{row.successes} / {row.requests}</td>
          <td>{row.requests_per_second}</td><td>{latency(row.p95_ms)}</td><td>{latency(row.p99_ms)}</td>
          <td>{latency(row.overhead_p95_ms)}</td><td>{latency(row.ttft_p95_ms)}</td>
          {report.spending && <td>{money(row.reported_cost)}</td>}<td>{money(row.estimated_cost)}</td>
          <td>{row.quality == null ? "—" : (100 * row.quality).toFixed(0) + "%"}</td><td>{row.fallbacks}</td>
          {report.configuration.recovery && <td>{latency(row.recovery_ms)} <small>{row.circuit_before_recovery} → {row.circuit_after_recovery}</small></td>}</tr>)}
      </Table><p className="subtle">{report.method}</p>
      {report.results.map(row => <details key={row.policy}><summary>{row.policy} request measurements</summary><Table headings={["#", "Model", "Status", "Latency", "Attempts"]}>
        {row.raw.map(trial => <tr key={trial.index}><td>{trial.index + 1}</td><td>{trial.model || "—"}</td><td><Badge value={trial.status}/></td>
          <td>{latency(trial.latency_ms)}</td><td>{trial.attempts?.map(a => a.provider + " · " + a.status).join(" → ")}</td></tr>)}
      </Table></details>)}
    </section>}
  </div>
}
