
import os

from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client


async def inspect_iqoption_mcp():
    url = os.getenv("IQOPTION_MCP_URL")
    token = os.getenv("IQOPTION_MCP_TOKEN")

    if not url or not token:
        return {
            "connected": False,
            "error": "Configuração MCP ausente.",
            "tools": [],
            "order_execution": False,
        }

    headers = {"Authorization": f"Bearer {token}"}

    try:
        async with streamablehttp_client(
            url=url,
            headers=headers,
            timeout=30,
            sse_read_timeout=60,
        ) as (read_stream, write_stream, _):

            async with ClientSession(
                read_stream, write_stream
            ) as session:

                await session.initialize()

                # Identifica as ferramentas disponíveis.
                result = await session.list_tools()

                tools = [
                    {
                        "name": tool.name,
                        "description": tool.description,
                        "input_schema": getattr(
                            tool, "inputSchema", {}
                        ),
                    }
                    for tool in result.tools
                ]

                # Consulta as permissões do token.
                capabilities = await session.call_tool(
                    "get_capabilities",
                    arguments={},
                )

                capability_data = []

                for item in capabilities.content:
                    if hasattr(item, "text"):
                        capability_data.append(item.text)

                return {
                    "connected": True,
                    "tools_count": len(tools),
                    "tools": tools,
                    "capabilities": capability_data,
                    "capabilities_error": (
                        "A consulta de permissões retornou erro."
                        if capabilities.isError else None
                    ),
                    "order_execution": False,
                }

    except Exception as exc:
        return {
            "connected": False,
            "error": type(exc).__name__,
            "tools": [],
            "order_execution": False,
        }
