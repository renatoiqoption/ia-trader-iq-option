
import json
import os

from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client


TIMEFRAMES = {
    "1m": 60,
    "5m": 300,
}

SUPPORTED_ASSETS = {
    "EUR/USD",
    "GBP/USD",
    "USD/JPY",
}


def _parse_result(result):
    """Converte o retorno MCP para estruturas Python."""
    if result.isError:
        raise RuntimeError("A ferramenta MCP retornou um erro.")

    output = []

    for item in result.content:
        if hasattr(item, "text"):
            raw = item.text
            try:
                output.append(json.loads(raw))
            except (json.JSONDecodeError, TypeError):
                output.append(raw)

    if len(output) == 1:
        return output[0]

    return output


async def _call_iqoption_tool(tool_name, arguments):
    """Abre uma sessão MCP e executa somente a ferramenta solicitada."""
    url = os.getenv("IQOPTION_MCP_URL")
    token = os.getenv("IQOPTION_MCP_TOKEN")

    if not url or not token:
        raise RuntimeError("Configuração MCP ausente.")

    headers = {
        "Authorization": f"Bearer {token}"
    }

    async with streamablehttp_client(
        url=url,
        headers=headers,
        timeout=30,
        sse_read_timeout=60,
    ) as (read_stream, write_stream, _):

        async with ClientSession(
            read_stream,
            write_stream
        ) as session:

            await session.initialize()

            result = await session.call_tool(
                tool_name,
                arguments=arguments,
            )

            return _parse_result(result)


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

    headers = {
        "Authorization": f"Bearer {token}"
    }

    try:
        async with streamablehttp_client(
            url=url,
            headers=headers,
            timeout=30,
            sse_read_timeout=60,
        ) as (read_stream, write_stream, _):

            async with ClientSession(
                read_stream,
                write_stream
            ) as session:

                await session.initialize()

                result = await session.list_tools()

                tools = [
                    {
                        "name": tool.name,
                        "description": tool.description,
                        "input_schema": getattr(
                            tool,
                            "inputSchema",
                            {},
                        ),
                    }
                    for tool in result.tools
                ]

                capabilities = await session.call_tool(
                    "get_capabilities",
                    arguments={},
                )

                capability_data = _parse_result(capabilities)

                return {
                    "connected": True,
                    "tools_count": len(tools),
                    "tools": tools,
                    "capabilities": capability_data,
                    "order_execution": False,
                }

    except Exception as exc:
        return {
            "connected": False,
            "error": type(exc).__name__,
            "tools": [],
            "order_execution": False,
        }


async def get_iqoption_assets():
    """Consulta os ativos disponíveis na IQ Option."""
    try:
        result = await _call_iqoption_tool(
            "list_assets",
            {"only_enabled": True},
        )

        return {
            "success": True,
            "assets": result,
        }

    except Exception as exc:
        return {
            "success": False,
            "error": type(exc).__name__,
            "assets": [],
        }


async def get_iqoption_candles(
    asset_id: int,
    timeframe: str,
    count: int = 100,
):
    """Consulta candles OHLC sem executar operações."""

    if timeframe not in TIMEFRAMES:
        raise ValueError(
            "Período inválido. Utilize 1m ou 5m."
        )

    if not isinstance(asset_id, int) or isinstance(asset_id, bool):
        raise ValueError("asset_id deve ser um número inteiro.")

    if not 50 <= count <= 1000:
        raise ValueError("count deve estar entre 50 e 1000.")

    size = TIMEFRAMES[timeframe]

    result = await _call_iqoption_tool(
        "get_candles",
        {
            "asset_id": asset_id,
            "size": size,
            "count": count,
        },
    )

    return {
        "success": True,
        "asset_id": asset_id,
        "timeframe": timeframe,
        "candle_size_seconds": size,
        "count": count,
        "candles": result,
        "execution_enabled": False,
    }
