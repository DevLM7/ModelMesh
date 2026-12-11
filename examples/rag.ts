const gateway = process.env.MM_URL || "http://127.0.0.1:8000"
const apiKey = process.env.MM_API_KEY
if (!apiKey) throw new Error("Set MM_API_KEY")
const headers = {"Content-Type": "application/json", Authorization: "Bearer " + apiKey}
const snippets = ["PostgreSQL stores model configuration and usage.", "Redis stores distributed coordination state."]
const question = "Which component coordinates rate limits?"
const embed = await fetch(gateway + "/v1/embeddings", {
  method: "POST", headers, body: JSON.stringify({model: "auto", input: [question, ...snippets]}),
})
if (!embed.ok) throw new Error(await embed.text())
const data: {data: {index: number; embedding: number[]}[]} = await embed.json()
const vectors = data.data.sort((a, b) => a.index - b.index).map(row => row.embedding)
function cosine(a: number[], b: number[]) {
  const dot = a.reduce((sum, value, i) => sum + value * b[i], 0)
  return dot / (Math.hypot(...a) * Math.hypot(...b) || 1)
}
const context = snippets.map((text, i) => ({text, rank: cosine(vectors[0], vectors[i + 1])})).sort((a, b) => b.rank - a.rank)
const response = await fetch(gateway + "/v1/chat/completions", {
  method: "POST", headers, body: JSON.stringify({model: "auto", mesh: {task: "rag"}, messages: [
    {role: "system", content: "Answer only from the provided snippets."},
    {role: "user", content: context.map(item => item.text).join("\n") + "\n" + question},
  ]}),
})
if (!response.ok) throw new Error(await response.text())
console.log((await response.json()).choices[0].message.content)
