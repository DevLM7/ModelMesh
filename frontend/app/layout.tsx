import type {Metadata} from "next"
import "./globals.css"

export const metadata: Metadata = {title: "ModelMesh Console", description: "Manage inference routing, reliability, and usage."}

export default function Layout({children}: Readonly<{children: React.ReactNode}>) {
  return <html lang="en"><body>{children}</body></html>
}
