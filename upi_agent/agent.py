import asyncio
import json
import uuid
import datetime
from typing import Any

from pydantic import BaseModel
from langchain_core.prompts import ChatPromptTemplate
from langchain_core.messages import ToolMessage, AIMessage, HumanMessage
from langchain_openai import ChatOpenAI
from langgraph.constants import START, END
from langgraph.graph import StateGraph

from .prompts import SYSTEM_PROMPT_TEMPLATE, HUMAN_PROMPT_TEMPLATE
from .schemas import AgentDecision
from .mcp_local.mcp_tools import load_mcp_tools
from .tools import output, error_handler
from .enums import Tool


def get_payment_agent(llm: ChatOpenAI):
    # ----------------------------
    # STATE
    # ----------------------------
    class AgentState(BaseModel):
        messages: list[Any]
        last_decision: Any = None
        date: str | None = None
        time: str | None = None
        amount: float | None = None
        sender_last4: str | None = None
        has_transaction_details: bool = False

    # ----------------------------
    # TOOLS
    # ----------------------------
    mcp_tools = load_mcp_tools()
    all_tools = [output, error_handler] + list(mcp_tools.values())

    # ----------------------------
    # PROMPT + LLM
    # ----------------------------
    prompt = ChatPromptTemplate.from_messages(
        [
            ("system", SYSTEM_PROMPT_TEMPLATE),
            ("human", HUMAN_PROMPT_TEMPLATE),
        ]
    )

    llm_with_structure = llm.with_structured_output(AgentDecision)
    llm_chain = prompt | llm_with_structure

    # ----------------------------
    # NODES
    # ----------------------------
    def process_input(state: AgentState):
        last_msg = state.messages[-1]
        user_input = last_msg.content if hasattr(last_msg, "content") else str(last_msg)

        chat_history = [
            m.content if hasattr(m, "content") else str(m)
            for m in state.messages[:-1]
        ]

        decision = llm_chain.invoke(
            {
                "user_input": user_input,
                "chat_history": chat_history,
                "available_tools": list(mcp_tools.keys()),
                "current_date": str(datetime.datetime.now()),
            }
        )

        state.last_decision = decision
        return state

    def router(state: AgentState):
        action = state.last_decision.action
        return action.value if hasattr(action, "value") else str(action)

    def tool_call_node(state: AgentState):
        decision = state.last_decision
        tool_name = decision.action.value if hasattr(decision.action, "value") else decision.action

        try:
            tool_input = (
                json.loads(decision.action_input)
                if isinstance(decision.action_input, str)
                else decision.action_input
            )

            if tool_name == "error_handler":
                tool_resp = error_handler.invoke(tool_input)

            elif tool_name == "get_transaction_details":
                tool_resp = asyncio.run(
                    mcp_tools["get_transaction_details"].ainvoke(tool_input)
                )

            else:
                tool_resp = {"error": f"Unknown tool: {tool_name}"}

            state.messages.append(
                ToolMessage(
                    content=str(tool_resp),
                    tool_call_id=str(uuid.uuid4()),
                )
            )

        except Exception as e:
            state.messages.append(
                ToolMessage(
                    content=str({"error": str(e)}),
                    tool_call_id=str(uuid.uuid4()),
                )
            )

        return state

    def output_node(state: AgentState):
        content = state.last_decision.action_input
        if isinstance(content, dict):
            content = content.get("message", str(content))

        state.messages.append(AIMessage(content=str(content)))
        return state

    # ----------------------------
    # GRAPH
    # ----------------------------
    graph = StateGraph(AgentState)

    graph.add_node("process_input", process_input)
    graph.add_node("tool_call", tool_call_node)
    graph.add_node("output", output_node)

    graph.add_edge(START, "process_input")

    graph.add_conditional_edges(
        "process_input",
        router,
        {
            "get_transaction_details": "tool_call",
            "error_handler": "tool_call",
            "output": "output",
        },
    )

    graph.add_edge("tool_call", "process_input")
    graph.add_edge("output", END)

    return graph.compile()

