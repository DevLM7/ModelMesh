"use client"

import {Copy, Plus, RefreshCw, X} from "lucide-react"
import {useEffect, useRef, useState} from "react"
import {api, errorMessage, label, money, type Row, type Session, useLoad} from "./lib"
import {Badge, Button, Empty, ErrorBox, Field, Loading, Table} from "./ui"

type Collection = "providers" | "models" | "budgets" | "policies" | "projects"
type Input = {key: string; name: string; type?: "boolean" | "number" | "secret" | "json" | "select" | "list" | "timestamp"; options?: string[]; hint?: string}
const field = (key: string, name: string, type?: Input["type"], options?: string[]): Input => ({key, name, type, options})
const definitions: Record<Collection, {singular: string; fields: Input[]; defaults: Record<string, unknown>}> = {
  providers: {singular: "provider", defaults: {kind: "openai", enabled: true, concurrency: 32, timeout: 25, retries: 1, rpm: 0, tpm: 0,
    failure_threshold: 3, cooldown: 10, failure_window: 30, half_open_probes: 1, recovery_threshold: 1}, fields: [
    field("label", "Display name"), field("kind", "Provider type", "select", ["openai", "gemini", "anthropic", "groq", "openrouter", "ollama", "custom", "mock"]),
    field("base_url", "Base URL"), {...field("credential", "Provider credential", "secret"), hint: "A blank value preserves the credential when the endpoint and provider type stay the same."},
    field("enabled", "Enabled", "boolean"), field("local", "Local deployment", "boolean"), field("private", "Private deployment", "boolean"),
    field("deployment", "Deployment tag"), field("concurrency", "Concurrent attempts", "number"), field("rpm", "Requests per minute", "number"),
    field("tpm", "Tokens per minute", "number"), field("timeout", "Provider timeout (s)", "number"), field("retries", "Retries", "number"),
    field("failure_threshold", "Failure threshold", "number"), field("failure_window", "Observation window (s)", "number"),
    field("cooldown", "Cooldown (s)", "number"), field("half_open_probes", "Half-open probes", "number"),
    field("recovery_threshold", "Recovery successes", "number"), field("mock", "Mock options (JSON)", "json"),
  ]},
  models: {singular: "model", defaults: {enabled: true, chat: true, sampling: true, context_window: 8192, output_limit: 1024,
    input_price: "0", output_price: "0", latency_ms: 500, reliability: .98, weight: 1, rpm: 0, tpm: 0}, fields: [
    field("label", "Display name"), field("provider", "Provider ID"), field("upstream", "Upstream model ID"), field("enabled", "Enabled", "boolean"),
    ...["chat", "streaming", "embeddings", "tools", "legacy_functions", "structured", "image", "stop", "sampling"].map(key => field(key, label(key), "boolean")),
    field("context_window", "Context window", "number"), field("output_limit", "Output token limit", "number"),
    field("input_price", "Input USD per million tokens"), field("output_price", "Output USD per million tokens"), field("cached_input_price", "Cached input USD per million tokens"),
    field("pricing_version", "Pricing version"), field("effective_at", "Pricing effective date (ISO UTC)"),
    field("latency_ms", "Initial latency (ms)", "number"), field("reliability", "Initial reliability (0–1)", "number"),
    field("quality", "Task quality estimates (JSON)", "json"), field("weight", "Rotation weight", "number"),
    field("rpm", "Requests per minute", "number"), field("tpm", "Tokens per minute", "number"),
  ]},
  policies: {singular: "policy", defaults: {strategy: "balanced", weights: {cost: .25, latency: .25, reliability: .25, quality: .2, availability: .05}, max_attempts: 3, cache_ttl: 0, exploration: .05, seed: 42}, fields: [
    field("strategy", "Strategy", "select", ["balanced", "least_cost", "lowest_latency", "reliability", "quality", "round_robin", "weighted_round_robin", "adaptive", "local_first", "privacy_first", "custom"]),
    ...["cost", "latency", "reliability", "quality", "availability"].map(key => field("weights." + key, label(key) + " weight", "number")),
    field("providers", "Allowed provider IDs", "list"), field("fallback", "Fallback model IDs (ordered)", "list"),
    field("max_attempts", "Maximum attempts", "number"), field("max_cost", "Maximum estimated request cost (USD)"),
    field("max_latency_ms", "Maximum estimated latency (ms)", "number"), field("cache_ttl", "Cache TTL (s)", "number"),
    field("semantic_embedding_model", "Semantic cache embedding model"), field("semantic_threshold", "Semantic similarity threshold", "number"),
    field("exploration", "Adaptive exploration (0–0.25)", "number"), field("seed", "Seed", "number"),
  ]},
  budgets: {singular: "budget", defaults: {scope: "tenant", period: "daily", hard: true, warning: .8}, fields: [
    field("scope", "Scope", "select", ["tenant", "project", "key"]), field("subject", "Project or key ID"),
    field("period", "Period", "select", ["daily", "monthly"]), field("limit", "Limit (USD)"),
    field("hard", "Enforce hard limit", "boolean"), field("warning", "Warning threshold (0–1)", "number"),
  ]},
  projects: {singular: "project", defaults: {default_policy: "balanced"}, fields: [
    field("label", "Project name"), field("default_policy", "Default policy ID"),
  ]},
}

function starting(definitions: Input[], data: Record<string, unknown>) {
  return Object.fromEntries(definitions.map(entry => {
    const [root, child] = entry.key.split(".")
    const value = child ? (data[root] as Record<string, unknown> | undefined)?.[child] : data[root]
    return [entry.key, entry.type === "boolean" ? Boolean(value) : value == null ? ""
      : entry.type === "json" ? JSON.stringify(value, null, 2)
      : entry.type === "list" && Array.isArray(value) ? value.join(", ") : String(value)]
  }))
}

function encode(definitions: Input[], values: Record<string, string | boolean>) {
  const data: Record<string, unknown> = {}
  for (const entry of definitions) {
    const raw = values[entry.key]
    if (raw === "") continue
    const value = entry.type === "boolean" ? raw : entry.type === "number" ? Number(raw)
      : entry.type === "json" ? JSON.parse(String(raw)) : entry.type === "list" ? String(raw).split(",").map(v => v.trim()).filter(Boolean)
      : entry.type === "timestamp" ? new Date(String(raw)).toISOString() : raw
    const [root, child] = entry.key.split(".")
    if (child) data[root] = {...data[root] as object, [child]: value}
    else data[root] = value
  }
  return data
}

function Inputs({fields, values, change}: {fields: Input[]; values: Record<string, string | boolean>; change: (key: string, value: string | boolean) => void}) {
  return <div className="grid two">{fields.map(input => {
    const value = values[input.key]
    return <Field key={input.key} name={input.name} hint={input.hint}>{
      input.type === "boolean" ? <input type="checkbox" checked={Boolean(value)} onChange={event => change(input.key, event.target.checked)}/>
      : input.type === "json" ? <textarea className="code" rows={4} value={String(value)} onChange={event => change(input.key, event.target.value)}/>
      : input.type === "select" ? <select value={String(value)} onChange={event => change(input.key, event.target.value)}>
        {input.options?.map(option => <option key={option} value={option}>{label(option)}</option>)}</select>
      : <input type={input.type === "secret" ? "password" : input.type === "timestamp" ? "datetime-local" : input.type === "number" ? "number" : "text"}
        autoComplete={input.type === "secret" ? "new-password" : undefined} step={input.type === "number" ? "any" : undefined} value={String(value)}
        onChange={event => change(input.key, event.target.value)}/>
    }</Field>
  })}</div>
}

function Editor({name, token, path, existing, defaults, fields, close, method = "PUT", hasId = true}: {
  name: string; token: string; path: string; existing?: Row; defaults: Record<string, unknown>;
  fields: Input[]; close: (result?: Row) => void; method?: "PUT" | "POST"; hasId?: boolean;
}) {
  const dialog = useRef<HTMLDialogElement>(null)
  const [id, setId] = useState(existing?.id || "")
  const [values, setValues] = useState(() => starting(fields, {...defaults, ...existing}))
  const [error, setError] = useState("")
  const [busy, setBusy] = useState(false)
  useEffect(() => {dialog.current?.showModal()}, [])
  return <dialog ref={dialog} aria-label={name} onCancel={event => {event.preventDefault(); if (!busy) close()}}><form className="stack" onSubmit={async event => {
    event.preventDefault()
    setBusy(true)
    setError("")
    try {
      close(await api<Row>(path + (hasId ? "/" + encodeURIComponent(id) : ""), token, {method, body: JSON.stringify(encode(fields, values))}))
    } catch (error) {setError(errorMessage(error))} finally {setBusy(false)}
  }}>
    <header className="panel-heading"><h2>{name}</h2><Button onClick={() => close()} disabled={busy} aria-label="Close editor"><X size={15}/></Button></header>
    {hasId && <Field name="ID"><input className="code" value={id} required pattern="[a-zA-Z0-9][a-zA-Z0-9._\-]{0,62}" readOnly={Boolean(existing)} onChange={event => setId(event.target.value)}/></Field>}
    <Inputs fields={fields} values={values} change={(name, value) => setValues({...values, [name]: value})}/>
    <ErrorBox message={error}/>
    <div className="toolbar"><Button type="submit" variant="primary" disabled={busy}>{busy ? "Saving…" : "Save"}</Button>
      <Button onClick={() => close()} disabled={busy}>Cancel</Button></div>
  </form></dialog>
}

export function Registry({token, kind, admin}: {token: string; kind: Collection; admin: boolean}) {
  const [revision, setRevision] = useState(0)
  const [editor, setEditor] = useState<Row | "new" | null>(null)
  const [error, setError] = useState("")
  const [action, setAction] = useState("")
  const [search, setSearch] = useState("")
  const [order, setOrder] = useState("id")
  const [inspected, setInspected] = useState<Row | null>(null)
  const resource = useLoad<Row[]>("/admin/" + kind, token, revision, kind === "providers" ? 10_000 : 0)
  const budgetEvents = useLoad<{id: string; budget: string; created_at: string}[]>(
    kind === "budgets" && admin ? "/admin/budget-events" : "", token, revision, 10_000)
  const def = definitions[kind]
  const rows = (resource.data ?? []).filter(row => [row.id, row.label, row.kind, row.provider, row.scope].join(" ").toLowerCase().includes(search.toLowerCase()))
    .sort((a, b) => String(a[order] ?? a.id).localeCompare(String(b[order] ?? b.id)))
  const columns = {
    providers: ["Provider", "Type", "State", "Circuit", "Active", "Health"],
    models: ["Model", "Provider", "State", "Context", "USD per million (in / out)", "Capabilities"],
    budgets: ["Budget", "Scope", "Period", "Limit", "Reported", "Estimated", "Reserved", "Remaining"],
    policies: ["Policy", "Strategy", "Attempts", "Cache TTL"], projects: ["Project", "Default policy"],
  }[kind]
  function cells(row: Row) {
    if (kind === "providers") return <><td><Badge value={String(row.kind)}/></td><td><Badge value={row.enabled ? "enabled" : "disabled"}/></td>
      <td><Badge value={String(row.circuit)}/></td><td>{String(row.active)}</td><td><Badge value={(row.health as {status: string} | null)?.status || "untested"}/></td></>
    if (kind === "models") return <><td>{String(row.provider)}</td><td><Badge value={row.enabled ? "enabled" : "disabled"}/></td>
      <td>{Number(row.context_window).toLocaleString()}</td><td>{money(row.input_price)} / {money(row.output_price)}</td>
      <td>{["chat", "streaming", "embeddings", "tools", "structured", "image"].filter(key => row[key]).join(" · ")}</td></>
    if (kind === "budgets") return <><td>{String(row.scope)} {row.subject ? String(row.subject) : ""}</td>
      <td>{String(row.period)} · {row.hard ? "Hard" : "Soft"} {Boolean(row.warning_reached) && <Badge value="threshold reached"/>}</td>{["limit", "actual", "estimated", "reserved", "remaining"].map(key => <td className="code" key={key}>{money(row[key])}</td>)}</>
    if (kind === "policies") return <><td>{label(String(row.strategy))}</td><td>{String(row.max_attempts)}</td><td>{String(row.cache_ttl)} s</td></>
    return <td>{String(row.default_policy)}</td>
  }
  return <section className="panel stack">
    <div className="toolbar"><input type="search" aria-label={"Search " + kind} placeholder={"Search " + kind} value={search} onChange={event => setSearch(event.target.value)}/>
      <select aria-label="Sort records" value={order} onChange={event => setOrder(event.target.value)}><option value="id">Sort by ID</option><option value="label">Sort by name</option></select>
      {admin && <Button onClick={() => setEditor("new")} variant="primary"><Plus size={15}/> New {def.singular}</Button>}
      <Button onClick={() => setRevision(revision + 1)} aria-label="Refresh"><RefreshCw size={14}/></Button>
    </div>
    <ErrorBox message={error || resource.error}/>
    {resource.loading ? <Loading/> : rows.length ? <Table headings={[...columns, "Actions"]}>
      {rows.map(row => <tr key={row.id}><td><button className="text-link" onClick={() => setInspected(row)}>{String(row.label || row.id)}</button>
        {row.label != null && row.label !== row.id && <><br/><small className="code">{row.id}</small></>}</td>{cells(row)}
        <td><div className="actions">{admin && <Button onClick={() => setEditor(row)}>Edit</Button>}
          {admin && kind === "providers" && <Button disabled={action === row.id} onClick={async () => {
            setAction(row.id)
            setError("")
            try {await api("/admin/providers/" + row.id + "/check", token, {method: "POST"}); setRevision(revision + 1)}
            catch (error) {setError(errorMessage(error))} finally {setAction("")}
          }}>Test connection</Button>}</div></td>
      </tr>)}</Table> : <Empty message={search ? "No matching records." : "No " + kind + " configured."}/>}
    {inspected && <section className="stack"><header className="panel-heading"><h3>{inspected.id}</h3><Button onClick={() => setInspected(null)}>Close details</Button></header><pre>{JSON.stringify(inspected, null, 2)}</pre></section>}
    {kind === "budgets" && admin && <section className="stack"><h3>Budget warnings</h3><ErrorBox message={budgetEvents.error}/>
      {budgetEvents.loading ? <Loading/> : budgetEvents.data?.length ? <Table headings={["Budget", "Warning recorded"]}>
        {budgetEvents.data.map(event => <tr key={event.id}><td>{event.budget}</td><td>{new Date(event.created_at).toLocaleString()}</td></tr>)}
      </Table> : <Empty message="No budget warnings recorded."/>}
    </section>}
    {editor && <Editor name={(editor === "new" ? "New " : "Edit ") + def.singular} token={token} path={"/admin/" + kind}
      defaults={def.defaults} fields={def.fields} existing={editor === "new" ? undefined : editor} close={saved => {
        setEditor(null); if (saved) {setRevision(revision + 1); setInspected(null)}
      }}/>}
  </section>
}

const keyFields = [
  field("label", "Key name"), field("project", "Project ID"), field("expires_at", "Expiration (local time)", "timestamp"),
  field("models", "Allowed model IDs", "list"), field("providers", "Allowed provider IDs", "list"),
  field("rpm", "Requests per minute", "number"), field("tpm", "Tokens per minute", "number"),
  field("concurrency", "Concurrent requests", "number"), field("private", "Private deployments only", "boolean"),
  field("allow_cache", "Allow opt-in caching", "boolean"), field("allow_mock", "Allow simulated providers", "boolean"),
]

export function KeysPage({token, project, admin}: {token: string; project: string; admin: boolean}) {
  const [revision, setRevision] = useState(0)
  const [show, setShow] = useState(false)
  const [secret, setSecret] = useState("")
  const [copied, setCopied] = useState(false)
  const [error, setError] = useState("")
  const keys = useLoad<Row[]>("/admin/keys", admin ? token : "", revision)
  if (!admin) return <Empty message="Workspace administrator permission is required."/>
  return <section className="panel stack">
    <div className="toolbar"><Button variant="primary" onClick={() => {setSecret(""); setCopied(false); setShow(true)}}><Plus size={15}/> Create API key</Button></div>
    <ErrorBox message={error || keys.error}/>
    {secret && <div className="stack" role="status"><h2>Copy your new key</h2><p className="subtle">The full key is shown once.</p>
      <code className="secret">{secret}</code><div className="toolbar"><Button onClick={async () => {
        try {await navigator.clipboard.writeText(secret); setCopied(true)} catch (error) {setError(errorMessage(error))}
      }}><Copy size={14}/>{copied ? "Copied" : "Copy key"}</Button><Button onClick={() => setSecret("")}>Dismiss</Button></div></div>}
    {keys.loading ? <Loading/> : keys.data?.length ? <Table headings={["Key", "Project", "Status", "Last used", "Expiration", "Requests/min", "Actions"]}>
      {keys.data.map(row => <tr key={row.id}><td>{String(row.label)}<br/><small className="code">{row.id}</small></td><td>{String(row.project)}</td>
        <td><Badge value={row.revoked ? "revoked" : row.expires_at && new Date(String(row.expires_at)) < new Date() ? "expired" : "enabled"}/></td>
        <td>{row.last_used ? new Date(String(row.last_used)).toLocaleString() : "—"}</td>
        <td>{row.expires_at ? new Date(String(row.expires_at)).toLocaleString() : "—"}</td><td>{String(row.rpm)}</td>
        <td><div className="actions"><a href={"#requests?key=" + row.id}>Usage</a>{!row.revoked && <Button variant="danger" onClick={async () => {
          if (!confirm("Revoke this key? Requests using it will be rejected.")) return
          try {await api("/admin/keys/" + row.id, token, {method: "DELETE"}); setRevision(revision + 1)} catch (error) {setError(errorMessage(error))}
        }}>Revoke</Button>}</div></td></tr>)}
    </Table> : <Empty message="Create a key to send your first inference request."/>}
    {show && <Editor name="Create API key" token={token} path="/admin/keys" method="POST" hasId={false}
      defaults={{project, rpm: 120, tpm: 100000, concurrency: 16}} fields={keyFields} close={saved => {
        setShow(false); if (saved) {setSecret(String(saved.key)); setRevision(revision + 1)}
      }}/>}
  </section>
}

export function SettingsPage({session, signedOut}: {session: Session; signedOut: () => void}) {
  const [revision, setRevision] = useState(0)
  const [editor, setEditor] = useState<"tenant" | "member" | "settings" | "password" | null>(null)
  const [error, setError] = useState("")
  const [project, setProject] = useState("default")
  const admin = session.role !== "viewer"
  const profile = useLoad<{workspace: Record<string, unknown>}>("/admin/session", session.token, revision)
  const workspaces = useLoad<Row[]>("/admin/tenants", session.token, revision)
  const members = useLoad<Row[]>("/admin/members", admin ? session.token : "", revision)
  const events = useLoad<Array<{actor: string; action: string; created_at: string}>>("/admin/audit", admin ? session.token : "", revision)
  const close = (row?: Row) => {setEditor(null); if (row) setRevision(revision + 1)}
  return <div className="stack">
    <section className="panel stack"><div className="panel-heading"><h2>Workspace and account</h2><div className="actions">
      <Button onClick={() => setEditor("password")}>Change password</Button>
      {admin && <Button disabled={!profile.data} onClick={() => setEditor("settings")}>Edit workspace</Button>}
      {session.role === "owner" && <Button onClick={() => setEditor("tenant")}>New workspace</Button>}
    </div></div><ErrorBox message={profile.error || workspaces.error || error}/>
    <div className="mini-row"><span>Signed in as</span><span>{session.username} · {session.role}</span></div>
    <div className="mini-row"><span>Workspaces</span><span>{workspaces.data?.map(row => row.id).join(", ") || session.tenant}</span></div>
    <div className="mini-row"><span>Retention</span><span>{String(profile.data?.workspace.retention_days ?? "—")} days</span></div>
    <div className="mini-row"><span>Chat content capture</span><span>{profile.data?.workspace.log_chat_content
      ? String(profile.data.workspace.content_retention_days) + " days" : "Off"}</span></div>
    {admin && <div className="toolbar"><label htmlFor="invalidate-project">Project ID</label><input id="invalidate-project" value={project} onChange={event => setProject(event.target.value)}/>
      <Button disabled={!project} onClick={async () => {
        setError("")
        try {await api("/admin/cache/" + encodeURIComponent(project) + "/invalidate", session.token, {method: "POST"}); setRevision(revision + 1)}
        catch (error) {setError(errorMessage(error))}
      }}>Invalidate exact cache</Button></div>}
    </section>
    <h2>Projects</h2><Registry token={session.token} kind="projects" admin={admin}/>
    {admin && <><section className="panel stack"><div className="panel-heading"><h2>Members</h2><Button onClick={() => setEditor("member")}>Add or update member</Button></div>
      <ErrorBox message={members.error}/>{members.data && <Table headings={["Username", "Role"]}>{members.data.map(row => <tr key={row.id}><td>{row.id}</td><td>{String(row.role)}</td></tr>)}</Table>}
    </section><section className="panel stack"><h2>Audit log</h2><ErrorBox message={events.error}/>
      {events.data?.length ? <Table headings={["Time", "Actor", "Action"]}>{events.data.map((row, index) => <tr key={index}><td>{new Date(row.created_at).toLocaleString()}</td><td>{row.actor}</td><td>{row.action}</td></tr>)}</Table> : <Empty message="No administrative changes recorded."/>}
    </section></>}
    {editor === "settings" && <Editor name="Edit workspace" token={session.token} path="/admin/settings" hasId={false} close={close}
      defaults={profile.data?.workspace || {}} fields={[field("label", "Workspace name"), field("rpm", "Requests per minute", "number"),
        field("tpm", "Tokens per minute", "number"), field("concurrency", "Concurrent requests", "number"), field("retention_days", "Retention days", "number"),
        {...field("log_chat_content", "Capture chat text", "boolean"), hint: "Workspace administrators can inspect captured text. Turning capture off deletes saved copies."},
        field("content_retention_days", "Chat content retention (days)", "number")]}/>}
    {editor === "member" && <Editor name="Add or update member" token={session.token} path="/admin/members" close={close}
      defaults={{role: "viewer"}} fields={[field("role", "Role", "select", ["viewer", "admin"]), field("password", "Password", "secret")]}/>}
    {editor === "tenant" && <Editor name="New workspace" token={session.token} path="/admin/tenants" method="POST" close={close}
      defaults={{}} fields={[field("settings.label", "Workspace name"), field("username", "Administrator username"), field("password", "Administrator password", "secret")]}/>}
    {editor === "password" && <Editor name="Change password" token={session.token} path="/admin/password"
      method="POST" hasId={false} defaults={{}}
      fields={[field("current", "Current password", "secret"), field("password", "New password", "secret")]}
      close={result => {close(result); if (result) signedOut()}}/>}
  </div>
}
