
import asyncio, os, sys
from pathlib import Path
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

def test_stdio_tools():
    async def probe(flag):
        env=dict(os.environ,DEEPEX_PN_ENABLE_WRITES=flag)
        p=StdioServerParameters(command=sys.executable,args=[str(Path(__file__).resolve().parents[1]/"pn_mcp.py")],env=env)
        async with stdio_client(p) as (r,w):
            async with ClientSession(r,w) as session:
                await session.initialize()
                result=await session.list_tools()
                return {tool.name for tool in result.tools}
    assert asyncio.run(probe("0"))=={"lookup","search_parts","get_part"}
    assert asyncio.run(probe("1"))=={"lookup","search_parts","get_part","create_draft_part","create_draft_revision"}
