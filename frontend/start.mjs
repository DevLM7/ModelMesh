import {cpSync} from "node:fs"
import {resolve} from "node:path"
import {pathToFileURL} from "node:url"

process.env.HOSTNAME ||= "127.0.0.1"
cpSync(".next/static", ".next/standalone/.next/static", {recursive: true})
await import(pathToFileURL(resolve(".next/standalone/server.js")).href)
