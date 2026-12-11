"""Local tool-call loop. Use a registry model with tool calling enabled."""

import os

from langchain_core.messages import HumanMessage, ToolMessage
from langchain_core.tools import tool
from langchain_openai import ChatOpenAI


@tool
def add(left: int, right: int) -> int:
    """Add two integers."""
    return left + right


model = ChatOpenAI(
    model=os.environ["MM_TOOL_MODEL"],
    api_key=os.environ["MM_API_KEY"],
    base_url=os.getenv("MM_URL", "http://127.0.0.1:8000") + "/v1",
)
messages = [HumanMessage(content="Use the add tool to calculate 12 + 31.")]
assistant = model.bind_tools([add]).invoke(messages)
if assistant.tool_calls:
    follow_up = [
        ToolMessage(content=str(add.invoke(call["args"])), tool_call_id=call["id"])
        for call in assistant.tool_calls
        if call["name"] == add.name
    ]
    assistant = model.invoke([*messages, assistant, *follow_up])
print(assistant.content)
