"use client"
import {Copy, Play, Square} from "lucide-react"
import {useEffect, useRef, useState} from "react"
import {Registry} from "./configuration"
import {api, errorMessage, label, latency, type Explanation, type Message, type Row, request, useLoad} from "./lib"
import {Explain} from "./observability"
import {Button, ErrorBox, Field} from "./ui"

export {BenchmarksPage} from "./experiments"

export function RoutingPage({token, project, admin}: {token: string; project: string; admin: boolean}) {
  const [result, setResult] = useState<Explanation>()
  const [error, setError] = useState("")
  const [running, setRunning] = useState(false)
  return <div className="stack">
    <Registry kind="policies" token={token} admin={admin}/>
    {admin && <form className="panel stack" onSubmit={async event => {
      event.preventDefault()
      const values = new FormData(event.currentTarget)
      setRunning(true)
      setError("")
      try {
        setResult(await api<Explanation>("/admin/routing/simulate", token, {
          method: "POST", body: JSON.stringify({project, request: {
            model: values.get("model"), messages: [{role: "user", content: values.get("prompt")}],
            max_tokens: Number(values.get("tokens")), stream: values.has("stream"), mesh: {
              private: values.has("private"), task: values.get("task") || undefined,
              max_cost: values.get("cost") || undefined,
              max_latency_ms: values.get("latency") ? Number(values.get("latency")) : undefined,
            },
          }}),
        }))
      } catch (error) {setError(errorMessage(error)); setResult(undefined)} finally {setRunning(false)}
    }}>
      <h2>Simulate a route</h2>
      <div className="grid three">
        <Field name="Model or auto:policy"><input name="model" defaultValue="auto" required/></Field>
        <Field name="Maximum output tokens"><input type="number" name="tokens" min={1} max={262144} defaultValue={128} required/></Field>
        <Field name="Task hint"><select name="task"><option value="">Classify automatically</option>
          {["general", "coding", "math", "summarization", "translation", "extraction", "structured", "classification", "rag", "creative", "multimodal"].map(id => <option key={id} value={id}>{label(id)}</option>)}
        </select></Field>
        <Field name="Maximum cost (USD)"><input type="number" name="cost" min={0} step="any"/></Field>
        <Field name="Maximum expected latency (ms)"><input type="number" name="latency" min={1}/></Field>
      </div>
      <Field name="Prompt"><textarea required name="prompt" rows={3}/></Field>
      <div className="checks"><label><input name="private" type="checkbox"/> Private models</label>
        <label><input name="stream" type="checkbox"/> Streaming required</label></div>
      <div><Button type="submit" variant="primary" disabled={running}><Play size={15}/>{running ? "Simulating…" : "Run simulation"}</Button></div>
      <ErrorBox message={error}/>
    </form>}
    {result && <section className="panel stack"><h2>Routing decision</h2><Explain explanation={result}/></section>}
  </div>
}

type Result = {model: string; text: string; id?: string; error?: string; usage?: number; millis?: number}

export function PlaygroundPage({token}: {token: string}) {
  const [history, setHistory] = useState<Message[]>([])
  const [results, setResults] = useState<Result[]>([])
  const [prompt, setPrompt] = useState("")
  const [running, setRunning] = useState(false)
  const [copied, setCopied] = useState(-1)
  const controller = useRef<AbortController | null>(null)
  const models = useLoad<Row[]>("/admin/models", token)
  useEffect(() => () => controller.current?.abort(), [])

  function update(index: number, patch: Partial<Result>) {
    setResults(previous => previous.map((row, i) => index === i ? {...row, ...patch} : row))
  }
  async function submit(event: React.FormEvent<HTMLFormElement>) {
    event.preventDefault()
    const values = new FormData(event.currentTarget)
    const selected = [String(values.get("model")), String(values.get("compare"))].filter(Boolean)
    const userMessage: Message = {role: "user", content: prompt}
    const system = String(values.get("system"))
    const messages: Message[] = [...(system ? [{role: "system" as const, content: system}] : []), ...history, userMessage]
    const stream = values.has("stream")
    const abort = new AbortController()
    controller.current = abort
    setRunning(true)
    setCopied(-1)
    setResults(selected.map(id => ({model: id, text: ""})))
    const replies = await Promise.all(selected.map(async (selectedModel, index) => {
      let text = ""
      const started = performance.now()
      try {
        const response = await request("/v1/chat/completions", String(values.get("key")).trim(), {
          method: "POST", signal: abort.signal,
          body: JSON.stringify({model: selectedModel, messages, max_completion_tokens: Number(values.get("maximum")),
            stream, stream_options: stream ? {include_usage: true} : undefined,
            temperature: values.get("temperature") ? Number(values.get("temperature")) : undefined,
            response_format: values.has("structured") ? {type: "json_object"} : undefined, mesh: {cache: values.has("cache")}}),
        })
        update(index, {id: response.headers.get("x-request-id") || undefined})
        if (stream) {
          if (!response.body) throw new Error("Streaming response is unavailable")
          const reader = response.body.pipeThrough(new TextDecoderStream()).getReader()
          let buffer = ""
          let complete = false
          try {
            while (true) {
              const part = await reader.read()
              if (part.done) break
              buffer += part.value
              for (let end = buffer.indexOf("\n\n"); end !== -1; end = buffer.indexOf("\n\n")) {
                const frame = buffer.slice(0, end)
                buffer = buffer.slice(end + 2)
                if (!frame.startsWith("data: ")) continue
                const body = frame.slice(6)
                if (body === "[DONE]") {complete = true; continue}
                const packet = JSON.parse(body)
                if (packet.error) throw new Error(packet.error.message)
                text += packet.choices?.[0]?.delta?.content || ""
                update(index, {text, model: packet.model || selectedModel, ...(packet.usage ? {usage: packet.usage.total_tokens} : {})})
              }
            }
          } finally {await reader.cancel().catch(() => undefined)}
          if (!complete) throw new Error("Stream ended before completion")
        } else {
          const packet = await response.json()
          text = packet.choices[0].message.content || ""
          update(index, {text, model: packet.model, usage: packet.usage?.total_tokens})
        }
        return text
      } catch (error) {
        update(index, {text, error: abort.signal.aborted ? "Request cancelled" : errorMessage(error)})
        return null
      } finally {update(index, {millis: performance.now() - started})}
    }))
    if (replies[0] !== null) {
      setHistory([...history, userMessage, {role: "assistant", content: replies[0]}])
      setPrompt("")
    }
    setRunning(false)
    controller.current = null
  }
  return <div className="stack">
    <form className="panel stack" onSubmit={submit}>
      <div className="grid three">
        <Field name="Inference API key"><input name="key" type="password" autoComplete="off" required placeholder="mmk_…"/></Field>
        <Field name="Model or auto:policy"><input name="model" list="gateway-models" defaultValue="auto" required/></Field>
        <Field name="Compare with"><input name="compare" list="gateway-models" placeholder="Optional model or policy"/></Field>
        <datalist id="gateway-models"><option value="auto"/>{models.data?.map(row => <option key={row.id} value={row.id}/>)}</datalist>
        <Field name="Maximum output tokens"><input type="number" name="maximum" min={1} max={262144} defaultValue={128} required/></Field>
        <Field name="Temperature"><input type="number" name="temperature" min={0} max={2} step=".1" placeholder="Provider default"/></Field>
      </div>
      <Field name="System prompt"><textarea name="system" rows={2}/></Field>
      {history.length > 0 && <div className="prompt-history" aria-label="Conversation history">{history.map((msg, index) =>
        <article key={index}><small>{label(msg.role)}</small><div>{msg.content}</div></article>)}</div>}
      <Field name="User prompt"><textarea value={prompt} onChange={e => setPrompt(e.target.value)} required rows={4}/></Field>
      <div className="checks"><label><input name="stream" type="checkbox" defaultChecked/> Stream response</label>
        <label><input name="structured" type="checkbox"/> JSON output</label><label><input name="cache" type="checkbox"/> Allow exact cache</label></div>
      <div className="toolbar">
        <Button variant="primary" type="submit" disabled={running}><Play size={15}/> Send request</Button>
        {running && <Button onClick={() => controller.current?.abort()}><Square size={14}/> Cancel request</Button>}
        <Button disabled={running || !history.length} onClick={() => setHistory([])}>Clear conversation</Button>
      </div>
    </form>
    {results.length > 0 && <div className={"grid " + (results.length > 1 ? "two" : "")}>
      {results.map((result, index) => <section className="panel stack" key={index}>
        <header className="panel-heading"><h2>{result.model}</h2><Button disabled={!result.text} onClick={async () => {
          try {await navigator.clipboard.writeText(result.text); setCopied(index)}
          catch (error) {update(index, {error: errorMessage(error)})}
        }}><Copy size={14}/>{copied === index ? "Copied" : "Copy"}</Button></header>
        <div className="output" aria-live={running ? "off" : "polite"}>{result.text || (running ? "Waiting for response…" : "")}</div>
        <ErrorBox message={result.error}/><div className="toolbar">
          {result.millis != null && <span className="code">{latency(result.millis)}</span>}
          {result.usage != null && <span className="code">{result.usage} tokens</span>}
          {result.id && <a href={"#requests?id=" + result.id}>Inspect routing</a>}
        </div></section>)}
    </div>}
  </div>
}
