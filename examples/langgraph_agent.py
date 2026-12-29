"""Run a LangGraph agent with one tool against a running AgentGate gateway, by hand.

This is a script, not a test: pytest does not collect it, and it calls the gateway only when you
run it. Start the gateway first, then:

    uv run python examples/langgraph_agent.py "What is the weather in Lisbon?"

GATEWAY_API_KEY must be set in the environment. To load it from .env in Git Bash, run
`set -a; . ./.env; set +a` first. GATEWAY_URL defaults to http://127.0.0.1:8000/v1.

MODEL sets the model name sent to the gateway. It defaults to claude-haiku-5-5. The gateway serves
only the names in its SERVED_MODELS, so for the Ollama backend set MODEL to a model it serves:

    MODEL=llama3.2:1b uv run python examples/langgraph_agent.py "What is the weather in Lisbon?"
"""

import os
import sys

from langchain.agents import create_agent
from langchain_core.messages import AIMessage, HumanMessage
from langchain_core.tools import tool
from langchain_openai import ChatOpenAI
from pydantic import SecretStr


@tool
def get_weather(city: str) -> str:
    """Get the current weather for a city."""
    return "18C and cloudy"


def main() -> None:
    if len(sys.argv) < 2:
        sys.exit('usage: uv run python examples/langgraph_agent.py "<question>"')
    key = os.environ.get("GATEWAY_API_KEY")
    if not key:
        sys.exit("GATEWAY_API_KEY is not set. See the module docstring.")

    model = ChatOpenAI(
        model=os.environ.get("MODEL", "claude-haiku-5-5"),
        base_url=os.environ.get("GATEWAY_URL", "http://127.0.0.1:8000/v1"),
        api_key=SecretStr(key),
    )
    agent = create_agent(model, [get_weather])
    result = agent.invoke({"messages": [HumanMessage(content=" ".join(sys.argv[1:]))]})

    for message in result["messages"]:
        if isinstance(message, AIMessage):
            for call in message.tool_calls:
                print(f"tool call: {call['name']}({call['args']})")
    print(result["messages"][-1].content)


if __name__ == "__main__":
    main()
