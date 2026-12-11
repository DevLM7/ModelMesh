"use client"

import {
  Activity, BarChart3, Boxes, ChevronRight, CircuitBoard, FlaskConical, Gauge, KeyRound, Layers3,
  LogOut, Network, PanelLeftClose, PanelLeftOpen, Play, Receipt, Search, Settings, Shield, Sun,
} from "lucide-react"
import {useState, useSyncExternalStore} from "react"
import {AnalyticsPage, RequestsPage} from "./observability"
import {Registry, KeysPage, SettingsPage} from "./configuration"
import {BenchmarksPage, PlaygroundPage, RoutingPage} from "./workflows"
import {api, errorMessage, type Row, type Session, useLoad} from "./lib"
import {Button, ErrorBox, Field} from "./ui"

const sections = [
  {label: "Observe", items: [
    ["overview", "Overview", Gauge], ["requests", "Request Explorer", Search], ["analytics", "Analytics", BarChart3],
  ]},
  {label: "Configure", items: [
    ["providers", "Providers", Boxes], ["models", "Models", Layers3], ["routing", "Routing Studio", Network],
    ["keys", "API Keys", KeyRound], ["budgets", "Budgets", Receipt],
  ]},
  {label: "Develop", items: [
    ["playground", "Playground", Play], ["failure", "Failure Laboratory", FlaskConical],
    ["benchmarks", "Benchmark Studio", Activity], ["settings", "Settings", Settings],
  ]},
] as const

const allPages = sections.flatMap(section => [...section.items])
const subscribe = (listener: () => void) => {
  window.addEventListener("hashchange", listener)
  return () => window.removeEventListener("hashchange", listener)
}
const route = () => window.location.hash.slice(1).split("?")[0] || "overview"
const subscribeSession = (listener: () => void) => {
  window.addEventListener("mesh-session", listener)
  return () => window.removeEventListener("mesh-session", listener)
}
const snapshot = () => sessionStorage.getItem("modelmesh-session") || ""
function updateSession(value?: Session) {
  if (value) sessionStorage.setItem("modelmesh-session", JSON.stringify(value))
  else sessionStorage.removeItem("modelmesh-session")
  window.dispatchEvent(new Event("mesh-session"))
}
export function openRequest(id: string) {
  window.location.hash = "requests?id=" + encodeURIComponent(id)
}

function Brand() {
  return <div className="brand"><span className="brand-icon"><CircuitBoard size={19}/></span><span className="hide-collapsed">ModelMesh</span></div>
}

function Login() {
  const ready = useSyncExternalStore(subscribeSession, () => true, () => false)
  const [tenant, setTenant] = useState("default")
  const [username, setUsername] = useState("admin")
  const [password, setPassword] = useState("")
  const [error, setError] = useState("")
  const [busy, setBusy] = useState(false)
  return <main className="login"><form className="panel stack" method="post" onSubmit={async event => {
    event.preventDefault()
    setError("")
    setBusy(true)
    try {updateSession(await api<Session>("/admin/session", undefined, {
      method: "POST", body: JSON.stringify({tenant, username, password}),
    }))} catch (error) {setError(errorMessage(error))} finally {setBusy(false)}
  }}>
    <Brand/>
    <div><h1>Sign in to your workspace</h1><p className="subtle">Use your ModelMesh administrator or viewer account.</p></div>
    <Field name="Workspace"><input value={tenant} onChange={event => setTenant(event.target.value)} disabled={!ready} required/></Field>
    <Field name="Username"><input autoComplete="username" value={username} onChange={event => setUsername(event.target.value)} disabled={!ready} required/></Field>
    <Field name="Password"><input type="password" autoComplete="current-password" value={password} onChange={event => setPassword(event.target.value)} disabled={!ready} required/></Field>
    <ErrorBox message={error}/>
    <Button disabled={!ready || busy} variant="primary" type="submit">{busy ? "Signing in…" : "Sign in"}</Button>
  </form></main>
}

export default function Dashboard() {
  const stored = useSyncExternalStore(subscribeSession, snapshot, () => "")
  const active = useSyncExternalStore(subscribe, route, () => "overview")
  const current = allPages.find(([key]) => key === active) ?? allPages[0]
  const [project, setProject] = useState("")
  const [light, setLight] = useState(false)
  const [collapsed, setCollapsed] = useState(false)
  const session: Session | null = stored ? JSON.parse(stored) : null
  const projects = useLoad<Row[]>("/admin/projects", session?.token || "", 0, 15_000)
  const whoami = useLoad<{workspace: {label: string}}>("/admin/session", session?.token || "")
  if (!session) return <Login/>
  const token = session.token
  const admin = session.role !== "viewer"
  const focus = project && projects.data?.some(item => item.id === project) ? project : ""
  const selected = focus || "default"
  let page: React.ReactNode
  switch (current[0]) {
    case "overview": case "analytics": page = <AnalyticsPage token={token} project={focus} overview={current[0] === "overview"}/>; break
    case "requests": page = <RequestsPage token={token} project={focus} admin={admin}/>; break
    case "providers": case "models": case "budgets":
      page = <Registry key={current[0]} token={token} kind={current[0]} admin={admin}/>; break
    case "keys": page = <KeysPage token={token} project={selected} admin={admin}/>; break
    case "routing": page = <RoutingPage token={token} project={selected} admin={admin}/>; break
    case "playground": page = <PlaygroundPage token={token}/>; break
    case "benchmarks": case "failure":
      page = <BenchmarksPage key={current[0]} token={token} failure={current[0] === "failure"} admin={admin}/>; break
    case "settings": page = <SettingsPage session={session} signedOut={updateSession}/>; break
  }
  return <div className={"shell" + (collapsed ? " collapsed" : "")} data-theme={light ? "light" : "dark"}>
    <aside className="sidebar">
      <Brand/>
      <div className="workspace hide-collapsed" title={session.tenant}>{whoami.data?.workspace.label || session.tenant}</div>
      {sections.map(section => <nav className="nav-group" key={section.label} aria-label={section.label}>
        <div className="nav-label hide-collapsed">{section.label}</div>
        {section.items.map(([id, name, Icon]) => <a className={"nav-item" + (current[0] === id ? " active" : "")}
          aria-current={current[0] === id ? "page" : undefined} title={name} href={"#" + id} key={id}><Icon size={16}/><span className="hide-collapsed">{name}</span></a>)}
      </nav>)}
      <div className="sidebar-footer">
        <button className="nav-item" onClick={() => setLight(!light)} title="Switch theme"><Sun size={16}/><span className="hide-collapsed">{light ? "Dark theme" : "Light theme"}</span></button>
        <button className="nav-item" onClick={async () => {
          try {await api("/admin/session", token, {method: "DELETE"})} finally {updateSession()}
        }} title="Sign out"><LogOut size={16}/><span className="hide-collapsed">Sign out</span></button>
      </div>
    </aside>
    <div className="main">
      <header className="topbar">
        <div className="toolbar">
          <Button variant="ghost" onClick={() => setCollapsed(!collapsed)} aria-label={collapsed ? "Expand navigation" : "Collapse navigation"}>
            {collapsed ? <PanelLeftOpen size={16}/> : <PanelLeftClose size={16}/>}
          </Button>
          <span className="breadcrumb">{session.tenant}<ChevronRight size={14}/>{current[1]}</span>
        </div>
        <div className="toolbar">
          <select aria-label="Project" value={focus} onChange={event => setProject(event.target.value)}>
            <option value="">All projects</option>{projects.data?.map(item => <option value={item.id} key={item.id}>{String(item.label)}</option>)}
          </select>
          <span className="badge"><Shield size={12}/>{session.username}</span>
        </div>
      </header>
      <main className="content">
        <div className="page-head"><h1>{current[1]}</h1></div>
        {whoami.error && <ErrorBox message={whoami.error + " Sign out and sign back in if the session expired."}/>}
        {page}
      </main>
    </div>
  </div>
}
