"""
FastMCP Echo Server

A minimal server for proving the deployment path. Replace it with your own.
"""

from datetime import datetime, timezone

from fastmcp import FastMCP

mcp = FastMCP("Echo Server")


@mcp.tool
def echo_tool(text: str) -> str:
    """Echo the input text"""
    return f"{text} with some extra text!"


@mcp.tool
def get_current_time() -> str:
    """Get the current UTC time"""
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


@mcp.resource("echo://static")
def echo_resource() -> str:
    return "Echo!"


@mcp.resource("echo://{text}")
def echo_template(text: str) -> str:
    """Echo the input text"""
    return f"Echo: {text}"


@mcp.prompt("echo")
def echo_prompt(text: str) -> str:
    return text
