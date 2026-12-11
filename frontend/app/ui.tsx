"use client"

import {CircleAlert, Database, LoaderCircle} from "lucide-react"
import {cloneElement, isValidElement, useId} from "react"
import {twMerge} from "tailwind-merge"
import {label} from "./lib"

export function Button({className, variant = "normal", ...props}: React.ComponentProps<"button"> & {variant?: "normal" | "primary" | "danger" | "ghost"}) {
  return <button type="button" className={twMerge("button", "button-" + variant, className)} {...props}/>
}

export function Field({name, children, hint}: {name: string; children: React.ReactNode; hint?: string}) {
  const id = useId()
  const control = isValidElement<{"aria-labelledby"?: string; "aria-describedby"?: string}>(children)
    ? cloneElement(children, {"aria-labelledby": id, "aria-describedby": hint ? id + "-hint" : undefined})
    : children
  return <label className="field"><span id={id}>{name}</span>{control}{hint && <small id={id + "-hint"}>{hint}</small>}</label>
}

export function Empty({message = "No records yet."}: {message?: string}) {
  return <div className="empty"><Database size={22}/><p>{message}</p></div>
}

export function ErrorBox({message}: {message?: string}) {
  return message && <div className="error" role="alert"><CircleAlert size={16}/><span>{message}</span></div>
}

export function Loading() {
  return <div className="empty" role="status"><LoaderCircle className="spin" size={20}/><span>Loading…</span></div>
}

export function Badge({value}: {value: string}) {
  const tone = ["success", "reachable", "complete", "enabled"].includes(value) ? "green"
    : ["running", "mock", "half_open", "estimated", "active"].includes(value) ? "amber"
    : ["failed", "open", "revoked", "interrupted"].includes(value) ? "red" : "muted"
  return <span className={"badge badge-" + tone}><i/>{label(value)}</span>
}

export function Table({headings, children}: {headings: string[]; children: React.ReactNode}) {
  return <div className="table-wrap"><table><thead><tr>{headings.map((heading, index) => <th key={index} scope="col">{heading}</th>)}</tr></thead><tbody>{children}</tbody></table></div>
}
