import type {NextConfig} from "next"

const config: NextConfig = {
  output: "standalone",
  agentRules: false,
  experimental: {agentUpgrade: false},
  poweredByHeader: false,
  async headers() {
    return [{source: "/:path*", headers: [
      {key: "X-Frame-Options", value: "DENY"},
      {key: "X-Content-Type-Options", value: "nosniff"},
      {key: "Referrer-Policy", value: "no-referrer"},
      {key: "Content-Security-Policy", value: "frame-ancestors 'none'; base-uri 'self'; object-src 'none'; form-action 'self'"},
    ]}]
  },
}
export default config
