import os

from openai import OpenAI

client = OpenAI(
    base_url=os.getenv("MM_URL", "http://127.0.0.1:8000") + "/v1", api_key=os.environ["MM_API_KEY"]
)
messages = [{"role": "user", "content": "Summarize the advantages of pooling HTTP connections."}]
for chunk in client.chat.completions.create(
    model="auto:balanced",
    messages=messages,
    stream=True,
    max_tokens=128,
    extra_body={"mesh": {"max_cost": "0.02", "task": "summarization"}},
):
    if chunk.choices:
        print(chunk.choices[0].delta.content or "", end="", flush=True)
print()
