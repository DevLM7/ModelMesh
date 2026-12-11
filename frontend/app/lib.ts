import {useEffect, useState} from "react"

export type Session = {token: string; tenant: string; username: string; role: "owner" | "admin" | "viewer"}
export type Row = {id: string; [key: string]: unknown}
export type RequestRow = {
  id: string; project: string; created_at: string; status: string; model: string | null;
  provider: string | null; latency_ms: number | null; cost: string; cache: string | null; kind: string | null;
}
export type Explanation = {
  requested_model: string; selected_model: string | null; selected_provider: string | null;
  selected_kind?: string; strategy: string; task: string; status?: string; cache?: string; ttft_ms?: number;
  total_cost?: string; latency_ms?: number;
  feedback?: number;
  candidates?: {model: string; provider: string; kind: string; estimated_cost: string; latency_ms: number;
    score: number; contributions: Record<string, number>; observations: number; exploration?: boolean}[];
  rejected?: {model: string; provider: string; reasons: string[]}[];
  attempts?: {id?: string; model: string; provider: string; status: string; latency_ms?: number; cost?: string; cost_source?: string;
    usage?: {total_tokens: number}}[];
}
export type Analytics = {
  total: number; success: number; avg_ms: number | null; p50_ms: number | null;
  p95_ms: number | null; p99_ms: number | null; ttft_p95_ms: number | null;
  cache: Record<string, number>; tokens: Record<string, number>; spend: Record<string, string>;
  groups: Record<string, Record<string, number>>; statuses: Record<string, number>;
  provider_cost: Record<string, string>; fallbacks: number; truncated: boolean;
  series: {day: string; requests: number; successes: number; cost: string; tokens: number}[];
}
export type Message = {role: "user" | "assistant" | "system"; content: string}

export class ApiError extends Error {
  constructor(message: string, readonly status: number) {super(message)}
}

export async function request(path: string, token?: string, init: RequestInit = {}) {
  const headers = new Headers(init.headers)
  if (token) headers.set("Authorization", "Bearer " + token)
  if (init.body) headers.set("Content-Type", "application/json")
  const response = await fetch("/gateway" + path, {...init, headers, cache: "no-store"})
  if (!response.ok) {
    const body = await response.json().catch(() => null)
    throw new ApiError(body?.error?.message ?? "Request failed (" + response.status + ")", response.status)
  }
  return response
}

export async function api<T>(path: string, token?: string, init?: RequestInit): Promise<T> {
  const response = await request(path, token, init)
  return response.status === 204 ? undefined as T : response.json()
}

export function errorMessage(error: unknown) {
  return error instanceof Error ? error.message : "The request failed."
}

export function useLoad<T>(path: string, token: string, revision = 0, poll = 0) {
  const [result, setResult] = useState<{key: string; data?: T; error?: string}>({key: ""})
  const key = path + "|" + revision + "|" + token
  useEffect(() => {
    if (!path || !token) return
    const controller = new AbortController()
    let running = false
    async function load() {
      if (running) return
      running = true
      try {
        const data = await api<T>(path, token, {signal: controller.signal})
        if (!controller.signal.aborted) setResult({key, data})
      } catch (error) {
        if (!controller.signal.aborted) setResult({key, error: errorMessage(error)})
      } finally {
        running = false
      }
    }
    void load()
    const timer = poll ? setInterval(() => void load(), poll) : null
    return () => {
      controller.abort()
      if (timer) clearInterval(timer)
    }
  }, [key, path, token, poll])
  return result.key === key ? {...result, loading: false} : {data: undefined, error: undefined, loading: Boolean(path && token)}
}

export const number = (value: number) => new Intl.NumberFormat().format(value)
export const money = (value: unknown) => new Intl.NumberFormat("en-US", {
  style: "currency", currency: "USD", maximumFractionDigits: 8,
}).format(Number(value ?? 0))
export const latency = (value: number | null | undefined) => value == null ? "—" : value.toFixed(1) + " ms"
export const label = (value: string) => value.replaceAll("_", " ").replace(/^./, string => string.toUpperCase())
export const query = (params: Record<string, string | number | undefined>) => {
  const search = new URLSearchParams()
  for (const [key, value] of Object.entries(params)) if (value !== "" && value !== undefined) search.set(key, String(value))
  return search.size ? "?" + search : ""
}

export async function download(path: string, token: string, filename: string) {
  const response = await request(path, token)
  const blob = URL.createObjectURL(await response.blob())
  const anchor = document.createElement("a")
  anchor.href = blob
  anchor.download = filename
  anchor.click()
  setTimeout(() => URL.revokeObjectURL(blob), 1000)
}
