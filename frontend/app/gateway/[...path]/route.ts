type Context = {params: Promise<{path: string[]}>}
const allowed = new Set(["admin", "v1", "health"])
const upstreamHeaders = ["authorization", "content-type"]
const responseHeaders = ["cache-control", "content-type", "content-disposition", "retry-after", "x-request-id", "x-accel-buffering"]

async function proxy(request: Request, {params}: Context) {
  const {path} = await params
  if (!allowed.has(path[0]) || path.some(part => part === "." || part === ".." || /[\\/]/.test(part))) {
    return Response.json({error: {message: "Gateway endpoint unavailable"}}, {status: 404})
  }
  const backend = process.env.MM_BACKEND_URL || "http://127.0.0.1:8000"
  const endpoint = new URL("/" + path.map(encodeURIComponent).join("/"), backend)
  endpoint.search = new URL(request.url).search
  const headers = new Headers()
  for (const name of upstreamHeaders) {
    const value = request.headers.get(name)
    if (value) headers.set(name, value)
  }
  try {
    const options: RequestInit & {duplex?: "half"} = {
      method: request.method, headers, cache: "no-store", redirect: "manual", signal: request.signal,
    }
    if (request.body && !["GET", "HEAD"].includes(request.method)) {
      options.body = request.body
      options.duplex = "half"
    }
    const response = await fetch(endpoint, options)
    if (response.status >= 300 && response.status < 400) {
      return Response.json({error: {message: "Unexpected gateway redirect"}}, {status: 502})
    }
    const output = new Headers()
    for (const name of responseHeaders) {
      const value = response.headers.get(name)
      if (value) output.set(name, value)
    }
    output.set("Cache-Control", "no-store")
    return new Response(response.body, {status: response.status, headers: output})
  } catch {
    return Response.json({error: {message: "Gateway is unavailable"}}, {status: 502})
  }
}

export const GET = proxy
export const POST = proxy
export const PUT = proxy
export const DELETE = proxy
