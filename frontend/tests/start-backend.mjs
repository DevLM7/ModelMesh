import {spawn, spawnSync} from "node:child_process"
import {resolve} from "node:path"

const python = process.env.MM_E2E_PYTHON ?? resolve(process.platform === "win32" ? ".venv/Scripts/python.exe" : ".venv/bin/python")
const migration = spawnSync(python, ["-m", "alembic", "upgrade", "head"], {stdio: "inherit"})
if (migration.status !== 0) process.exit(migration.status ?? 1)
const server = spawn(python, ["-m", "modelmesh.cli", "serve", "--port", process.env.MM_E2E_BACKEND_PORT ?? "18896"], {stdio: "inherit"})
server.on("exit", code => process.exit(code ?? 0))
for (const signal of ["SIGINT", "SIGTERM"]) process.on(signal, () => server.kill(signal))
