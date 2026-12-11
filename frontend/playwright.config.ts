import {randomBytes, randomInt} from "node:crypto"
import {mkdirSync, mkdtempSync} from "node:fs"
import {tmpdir} from "node:os"
import {join, resolve} from "node:path"
import {defineConfig, devices} from "@playwright/test"

const folder = process.env.MM_E2E_FOLDER || mkdtempSync(join(tmpdir(), "modelmesh-e2e-"))
mkdirSync(folder, {recursive: true})
process.env.MM_E2E_FOLDER = folder
process.env.MM_E2E_ADMIN_PASSWORD ||= randomBytes(24).toString("hex")
process.env.MM_E2E_SECRET ||= randomBytes(32).toString("hex")
const sqlite = folder.replaceAll("\\", "/") + "/suite.db"
const backendPort = process.env.MM_E2E_BACKEND_PORT ||= String(randomInt(19000, 29000))
const consolePort = process.env.MM_E2E_CONSOLE_PORT ||= String(randomInt(30000, 40000))
export default defineConfig({
  testDir: "./tests",
  workers: 1,
  timeout: 45_000,
  use: {
    ...devices["Desktop Chrome"], baseURL: "http://127.0.0.1:" + consolePort,
    channel: process.env.MM_E2E_BROWSER || undefined,
    trace: "retain-on-failure",
  },
  webServer: [
    {
      command: "node frontend/tests/start-backend.mjs",
      cwd: resolve(".."),
      env: {MM_ENV: "test", MM_DEMO: "true", MM_SECRET: process.env.MM_E2E_SECRET,
            MM_ADMIN_PASSWORD: process.env.MM_E2E_ADMIN_PASSWORD, MM_E2E_BACKEND_PORT: backendPort,
            MM_DATABASE_URL: "sqlite+aiosqlite:///" + sqlite},
      url: "http://127.0.0.1:" + backendPort + "/ready", timeout: 120_000, reuseExistingServer: false,
    },
    {
      command: process.env.MM_E2E_PRODUCTION ? "npm run start" : "npm run dev -- --hostname 127.0.0.1 --port " + consolePort,
      env: {NEXT_TELEMETRY_DISABLED: "1", PORT: consolePort, HOSTNAME: "127.0.0.1", MM_BACKEND_URL: "http://127.0.0.1:" + backendPort},
      url: "http://127.0.0.1:" + consolePort, timeout: 120_000, reuseExistingServer: false,
    },
  ],
})
