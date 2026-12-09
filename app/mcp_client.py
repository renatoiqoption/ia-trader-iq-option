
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
                result = await session.list_tools()

                tools = [
                    {
                        "name": tool.name,
                        "description": tool.description,
                    }
                    for tool in result.tools
                ]

                return {
                    "connected": True,
                    "tools": tools,
                    "tools_count": len(tools),
                }

    except Exception as exc:
        return {
            "connected": False,
            "error": type(exc).__name__,
            "tools": [],
        }
