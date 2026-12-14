import asyncio
import re
from unicodedata import normalize

from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.runnables import RunnableConfig
from langchain_core.tools import BaseTool
from langgraph.graph import MessagesState
from langgraph.prebuilt import ToolNode

from .tools import describe_tool_error


def _call_key(call):
    name, args = call["name"], call["args"]
    if name == "buscar_documentacion" and args.keys() == {"consulta"}:
        query = args["consulta"]
        if isinstance(query, str) and 1 <= len(query.strip()) <= 600:
            query = query.strip()
            normalized = normalize("NFC", query)
            if all(char.isalnum() or char.isspace() or char in "¿?¡!" for char in normalized):
                query = " ".join(normalized.split()).lower()
            return name, query
    if name == "consultar_fragmento" and args.keys() == {"fragmento_id"}:
        fragment = args["fragmento_id"]
        if isinstance(fragment, str) and re.fullmatch(r"[0-9a-f]{64}", fragment):
            return name, fragment
    return None


def _successful_results(state: MessagesState):
    keys_by_id = {}
    results = {}
    for message in state["messages"]:
        if isinstance(message, HumanMessage):
            keys_by_id.clear()
            results.clear()
        elif isinstance(message, AIMessage):
            for call in message.tool_calls:
                keys_by_id[call["id"]] = _call_key(call)
        elif isinstance(message, ToolMessage) and message.status == "success":
            key = keys_by_id.get(message.tool_call_id)
            if key is not None:
                results.setdefault(key, message)
    return results


def build_tool_node(tools: list[BaseTool]):
    async def call_tools(state: MessagesState, config: RunnableConfig):
        previous = _successful_results(state)
        pending = {}

        async def deduplicate(request, execute):
            key = _call_key(request.tool_call) if request.tool is not None else None
            if key is None:
                return await execute(request)

            result = previous.get(key)
            if result is None:
                task = pending.get(key)
                if task is None:
                    task = pending[key] = asyncio.create_task(execute(request))
                    return await task
                result = await task

            if not isinstance(result, ToolMessage):
                return await execute(request)
            metadata = {**result.additional_kwargs, "reutilizado_de": result.tool_call_id}
            return result.model_copy(update={
                "id": None,
                "tool_call_id": request.tool_call["id"],
                "additional_kwargs": metadata,
            })

        node = ToolNode(tools, handle_tool_errors=describe_tool_error, awrap_tool_call=deduplicate)
        return await node.ainvoke(state, config)

    return call_tools
