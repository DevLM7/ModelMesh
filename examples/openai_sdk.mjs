import OpenAI from "openai"

const baseURL = (process.env.MM_URL || "http://127.0.0.1:8000") + "/v1"
const client = new OpenAI({apiKey: process.env.MM_API_KEY, baseURL})
const stream = await client.chat.completions.create({
  model: "auto:balanced", messages: [{role: "user", content: "Explain request coalescing."}], stream: true,
})
for await (const event of stream) process.stdout.write(event.choices[0]?.delta.content ?? "")
process.stdout.write("\n")
