"use client"

import {Activity, CircleCheck, Clock3, Coins, DatabaseZap, Download, Gauge, Layers3, Repeat2} from "lucide-react"
import {useState, useSyncExternalStore} from "react"
import {Area, AreaChart, Bar, BarChart, CartesianGrid, ResponsiveContainer, Tooltip, XAxis, YAxis} from "recharts"
import {api, type Analytics, type Explanation, type RequestRow, download, errorMessage, label, latency, money, number, query, useLoad} from "./lib"
import {openRequest} from "./page"
import {Badge, Button, Empty, ErrorBox, Field, Loading, Table} from "./ui"

const tooltip = {background: "var(--panel)", border: "1px solid var(--line)", borderRadius: 7}
const axis = {tick: {fill: "var(--muted)", fontSize: 11}, axisLine: {stroke: "var(--line)"}}
const subscribe = (callback: () => void) => {window.addEventListener("hashchange", callback); return () => window.removeEventListener("hashchange", callback)}
const hash = () => new URLSearchParams(window.location.hash.split("?")[1]).get("id") || ""

function Recent({data}: {data: RequestRow[]}) {
  if (!data.length) return <Empty message="No matching inference requests."/>
  return <Table headings={["Request", "Project", "Model", "Provider", "Status", "Latency", "Cost", "Time"]}>
    {data.map(row => <tr key={row.id}>
      <td><button className="text-link code" onClick={() => openRequest(row.id)} title={row.id}>{row.id.slice(0, 12)}</button></td>
      <td>{row.project}</td><td>{row.model || "—"} {row.kind === "mock" && <Badge value="mock"/>}</td>
      <td>{row.provider || "—"}</td><td><Badge value={row.status}/></td>
      <td className="code">{latency(row.latency_ms)}</td><td className="code">{money(row.cost)}</td>
      <td className="subtle">{new Date(row.created_at).toLocaleString()}</td>
    </tr>)}
  </Table>
}

export function AnalyticsPage({token, project, overview}: {token: string; project: string; overview: boolean}) {
  const [days, setDays] = useState(7)
  const time = useLoad<{data: RequestRow[]}>("/admin/requests" + query({limit: 6, project}), overview ? token : "", 0, 8000)
  const stats = useLoad<Analytics>("/admin/analytics" + query({days, project}), token, 0, 8000)
  const providers = useLoad<Array<{id: string; kind: string; circuit: string; health: {status: string} | null}>>("/admin/providers", overview ? token : "", 0, 8000)
  if (stats.error) return <ErrorBox message={stats.error}/>
  if (!stats.data) return <Loading/>
  const data = stats.data
  const success = data.total ? (100 * data.success / data.total).toFixed(1) + "%" : "—"
  const hits = (data.cache.hit ?? 0) + (data.cache.miss ?? 0)
  const metrics = [
    ["Requests", number(data.total), Activity], ["Success rate", success, CircleCheck],
    ["Average latency", latency(data.avg_ms), Clock3], ["P95 latency", latency(data.p95_ms), Gauge],
    ["Tokens", number(Object.values(data.tokens).reduce((a, b) => a + b, 0)), Layers3],
    ["Reported cost", money(data.spend.actual), Coins], ["Estimated cost", money(data.spend.estimated), Coins],
    ["Exact cache hit rate", hits ? (100 * (data.cache.hit ?? 0) / hits).toFixed(1) + "%" : "—", DatabaseZap],
  ] as const
  return <div className="stack">
    <div className="toolbar"><select aria-label="Date range" value={days} onChange={event => setDays(Number(event.target.value))}>
      {[1, 7, 30, 90].map(day => <option key={day} value={day}>Last {day} {day === 1 ? "day" : "days"}</option>)}
    </select><span className="subtle">UTC activity · {project || "All projects"}</span></div>
    {data.truncated && <div className="error">The query reached its display limit. Choose a smaller date range.</div>}
    <div className="grid metrics-grid">{metrics.map(([name, value, Icon]) => <section className="panel" key={name}>
      <div className="metric-label">{name}<Icon size={15}/></div><div className="metric">{value}</div>
    </section>)}</div>
    <div className="grid split">
      <section className="panel"><header className="panel-heading"><h2>Request volume</h2></header>
        {data.series.length ? <div className="chart"><ResponsiveContainer><AreaChart data={data.series}>
          <CartesianGrid stroke="var(--line)" vertical={false}/><XAxis dataKey="day" {...axis}/><YAxis allowDecimals={false} {...axis}/>
          <Tooltip contentStyle={tooltip}/><Area dataKey="requests" stroke="var(--accent)" fill="var(--accent-bg)"/>
          <Area dataKey="successes" stroke="var(--green)" fill="none"/>
        </AreaChart></ResponsiveContainer></div> : <Empty message="Request activity appears after your first gateway call."/>}
      </section>
      <section className="panel"><header className="panel-heading"><h2>Spend by provider</h2></header>
        {Object.values(data.provider_cost).some(cost => Number(cost) > 0) ? <div className="chart"><ResponsiveContainer><BarChart data={Object.entries(data.provider_cost).map(([name, cost]) => ({name, cost: Number(cost)}))}>
          <CartesianGrid stroke="var(--line)" vertical={false}/><XAxis dataKey="name" {...axis}/><YAxis tickFormatter={value => money(value)} {...axis}/>
          <Tooltip contentStyle={tooltip} formatter={value => money(value)}/><Bar dataKey="cost" fill="var(--accent)" radius={[4, 4, 0, 0]}/>
        </BarChart></ResponsiveContainer></div> : <Empty message="No provider spend in the selected range."/>}
      </section>
    </div>
    {overview ? <>
      <section className="panel"><header className="panel-heading"><h2>Recent requests</h2><a href="#requests">Open explorer</a></header>
        <ErrorBox message={time.error}/>{time.data ? <Recent data={time.data.data}/> : time.loading && <Loading/>}
      </section>
      <div className="grid split"><section className="panel"><h2>Provider availability</h2><ErrorBox message={providers.error}/>
        {providers.data?.length ? <div className="mini-list">{providers.data.map(provider => <div className="mini-row" key={provider.id}>
          <span className="code">{provider.id}</span><span className="actions">{provider.kind === "mock" && <Badge value="mock"/>}<Badge value={provider.circuit}/><Badge value={provider.health?.status || "untested"}/></span>
        </div>)}</div> : providers.loading ? <Loading/> : <Empty message="No providers configured."/>}
      </section><section className="panel"><h2>Incidents in range</h2>
        <div className="mini-list">{Object.entries(data.statuses).filter(([status]) => status !== "success").map(([status, count]) =>
          <div className="mini-row" key={status}><Badge value={status}/><span className="code">{count}</span></div>)}</div>
        {data.total === data.success && <Empty message="No incidents recorded in this range."/>}
      </section></div>
    </> : <>
      <div className="grid three">{Object.entries(data.groups).map(([name, values]) => <section className="panel" key={name}>
        <h2>{label(name)} usage</h2>
        {Object.keys(values).length ? <div className="mini-list">{Object.entries(values).map(([id, count]) =>
          <div className="mini-row" key={id}><span>{id}</span><span className="code">{count}</span></div>)}</div> : <Empty/>}
      </section>)}</div>
      <div className="grid split"><section className="panel"><h2>Tokens and spend by day</h2>
        {data.series.length ? <Table headings={["UTC day", "Requests", "Tokens", "Cost"]}>{data.series.map(day =>
          <tr key={day.day}><td>{day.day}</td><td>{number(day.requests)}</td><td>{number(day.tokens)}</td><td>{money(day.cost)}</td></tr>
        )}</Table> : <Empty/>}
      </section><section className="panel"><h2>Latency and fallback</h2>
        {[["P50", latency(data.p50_ms)], ["P95", latency(data.p95_ms)], ["P99", latency(data.p99_ms)],
          ["P95 first token", latency(data.ttft_p95_ms)], ["Fallbacks", number(data.fallbacks)]].map(([name, value]) =>
          <div className="mini-row" key={name}><span>{name}</span><span className="code">{value}</span></div>)}
        <div className="mini-row"><Repeat2 size={16}/><a href="#requests">Inspect and export requests</a></div>
      </section></div>
    </>}
  </div>
}

export function Explain({explanation}: {explanation: Explanation}) {
  const data = explanation
  return <div className="stack">
    <div className="toolbar">
      <Badge value={data.strategy || "routing"}/><Badge value={data.task || "unknown"}/>
      <strong>{data.selected_model || "No eligible model"}</strong>
      {data.selected_kind && <Badge value={data.selected_kind}/>}
      {data.status && <Badge value={data.status}/>}
      {data.cache && <span className="subtle">Cache {data.cache}</span>}
      {data.total_cost && <span className="code">{money(data.total_cost)}</span>}
      {data.latency_ms != null && <span className="code">{latency(data.latency_ms)} total</span>}
      {data.ttft_ms != null && <span className="code">{latency(data.ttft_ms)} first token</span>}
    </div>
    {!!data.candidates?.length && <Table headings={["Model", "Provider", "Score", "Estimated cost", "Latency", "Score contributions"]}>
      {data.candidates.map(row => <tr key={row.model}><td className="code">{row.model}</td><td>{row.provider}</td>
        <td>{row.score.toFixed(3)}{row.exploration ? " · exploration" : ""}</td>
        <td>{money(row.estimated_cost)}</td><td>{latency(row.latency_ms)}</td>
        <td className="code">{Object.entries(row.contributions).map(([key, value]) => key + " " + value.toFixed(2)).join(" · ")}</td>
      </tr>)}</Table>}
    {!!data.rejected?.length && <details><summary>Rejected candidates ({data.rejected.length})</summary>
      <Table headings={["Model", "Provider", "Reasons"]}>{data.rejected.map(row =>
        <tr key={row.model}><td>{row.model}</td><td>{row.provider}</td><td>{row.reasons.join(" · ")}</td></tr>
      )}</Table></details>}
    {!!data.attempts?.length && <><h3>Provider attempts</h3><Table headings={["Attempt", "Provider", "Model", "Outcome", "Latency", "Tokens", "Cost"]}>
      {data.attempts.map((a, index) => <tr key={a.id || index}><td>{index + 1}</td><td>{a.provider}</td>
        <td>{a.model}</td><td><Badge value={a.status}/></td><td>{latency(a.latency_ms)}</td>
        <td>{a.usage?.total_tokens ?? "—"}</td><td>{a.cost == null ? "—" : money(a.cost)} {a.cost_source && <small>{a.cost_source}</small>}</td></tr>)}
    </Table></>}
    <details><summary>Decision JSON</summary><pre>{JSON.stringify(data, null, 2)}</pre></details>
  </div>
}

function CapturedChat({token, id}: {token: string; id: string}) {
  const [visible, setVisible] = useState(false)
  return <div className="stack">
    <div><Button aria-expanded={visible} onClick={() => setVisible(!visible)}>{visible ? "Hide captured chat" : "View captured chat"}</Button></div>
    {visible && <CapturedChatDetails token={token} id={id}/>}
  </div>
}

function CapturedChatDetails({token, id}: {token: string; id: string}) {
  const content = useLoad<{messages: {role: string; content: string}[]; response: string; expires_at: string}>(
    "/admin/requests/" + encodeURIComponent(id) + "/content", token)
  return <>
    {content.loading && <Loading/>}<ErrorBox message={content.error}/>
    {content.data && <>
      {content.data.messages.map((entry, index) => <div key={index}><h4>{label(entry.role)}</h4><pre>{entry.content}</pre></div>)}
      {content.data.response && <div><h4>Response</h4><pre>{content.data.response}</pre></div>}
      <small>Expires {new Date(content.data.expires_at).toLocaleString()}</small>
    </>}
  </>
}

export function RequestsPage({token, project, admin}: {token: string; project: string; admin: boolean}) {
  const selected = useSyncExternalStore(subscribe, hash, () => "")
  const [filters, setFilters] = useState(() => ({id: "", model: "", provider: "", status: "", after: "", before: "", min_latency: "",
    key_id: typeof window === "undefined" ? "" : new URLSearchParams(window.location.hash.split("?")[1]).get("key") || ""}))
  const [offset, setOffset] = useState(0)
  const [revision, setRevision] = useState(0)
  const [error, setError] = useState("")
  const path = "/admin/requests" + query({...filters, project, offset, limit: 25,
    after: filters.after ? new Date(filters.after + "T00:00:00").getTime() / 1000 : undefined,
    before: filters.before ? new Date(filters.before + "T23:59:59").getTime() / 1000 : undefined})
  const results = useLoad<{data: RequestRow[]; has_more: boolean}>(path, token)
  const inspected = useLoad<{explanation: Explanation; content_available?: boolean}>(selected ? "/admin/requests/" + encodeURIComponent(selected) : "", token, revision)
  return <div className="stack">
    {selected && <section className="panel stack"><header className="panel-heading"><h2 className="code">{selected}</h2>
      <a href="#requests">Close inspection</a></header><ErrorBox message={inspected.error}/>
      {inspected.loading && <Loading/>}{inspected.data && <Explain explanation={inspected.data.explanation}/>}
      {admin && inspected.data?.content_available && <CapturedChat key={selected} token={token} id={selected}/>}
      {inspected.data?.explanation.feedback != null && <div className="subtle">Recorded quality score {inspected.data.explanation.feedback}</div>}
      {admin && inspected.data?.explanation.status === "success" && inspected.data.explanation.feedback == null &&
        !["hit", "semantic_hit"].includes(inspected.data.explanation.cache || "") &&
        <form className="toolbar" onSubmit={async event => {
          event.preventDefault()
          const values = new FormData(event.currentTarget)
          setError("")
          try {
            await api("/admin/requests/" + encodeURIComponent(selected) + "/feedback", token, {
              method: "POST", body: JSON.stringify({score: Number(values.get("score"))}),
            })
            setRevision(revision + 1)
          } catch (error) {setError(errorMessage(error))}
        }}>
          <label htmlFor="quality-score">Quality score (0–1)</label><input id="quality-score" type="number" name="score" min={0} max={1} step="any" required/>
          <Button type="submit">Record quality</Button>
        </form>}
    </section>}
    <section className="panel stack"><div className="grid three">{[
      ["id", "Request ID prefix"], ["model", "Model ID"], ["provider", "Provider ID"], ["status", "Status"],
      ["after", "Start date"], ["before", "End date"], ["min_latency", "Minimum latency (ms)"], ["key_id", "API key ID"],
    ].map(([key, name]) => <Field name={name} key={key}><input type={["after", "before"].includes(key) ? "date" : key === "min_latency" ? "number" : "text"}
      value={filters[key as keyof typeof filters]} onChange={event => {setFilters({...filters, [key]: event.target.value}); setOffset(0)}}/></Field>)}</div>
      <div className="toolbar"><Button onClick={() => void download(path + "&export=true", token, "modelmesh-requests.csv").catch(e => setError(errorMessage(e)))}><Download size={15}/> Export page</Button></div>
      <ErrorBox message={error || results.error}/>
      {results.loading && <Loading/>}{results.data && <Recent data={results.data.data}/>}
      <div className="toolbar"><Button onClick={() => setOffset(Math.max(0, offset - 25))} disabled={!offset}>Previous</Button>
        <span className="subtle">Page {1 + offset / 25}</span>
        <Button onClick={() => setOffset(offset + 25)} disabled={!results.data?.has_more}>Next</Button></div>
    </section>
  </div>
}
