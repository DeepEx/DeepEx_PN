
"""Local stdio MCP. No production DB access. Write tools are opt-in."""
import os, json
from urllib.request import Request, urlopen
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse, quote, urlencode
from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations
server=MCPServer("DeepEx PN")
base=(os.environ.get("DEEPEX_PN_BASE_URL") or "").rstrip("/")
allow_http=os.environ.get("DEEPEX_PN_ALLOW_INSECURE_HTTP")=="1"
write_enabled=os.environ.get("DEEPEX_PN_ENABLE_WRITES")=="1"
def call(path, *, body=None, key=None):
    u=urlparse(base)
    if not u.hostname or u.username or u.password or u.query or u.fragment or u.scheme not in ("http","https"):
        raise ValueError("Configure DEEPEX_PN_BASE_URL")
    if u.scheme!="https" and not allow_http:
        raise ValueError("HTTPS required; explicitly opt into trusted LAN HTTP if necessary")
    token=os.environ.get("DEEPEX_PN_WRITE_TOKEN" if body is not None else "DEEPEX_PN_API_TOKEN","")
    if not token: raise ValueError("Missing credential")
    headers={"Authorization":"Bearer "+token, "Accept":"application/json"}
    if body is not None:
        if not write_enabled or not key: raise ValueError("Write not enabled / idempotency key missing")
        headers.update({"Content-Type":"application/json","Idempotency-Key":key})
    req=Request(base+"/api/v1"+path, data=None if body is None else json.dumps(body).encode(),headers=headers)
    # Disable redirect following to avoid forwarding bearer credentials to a different origin.
    from urllib.request import build_opener,HTTPRedirectHandler
    class NoRedirect(HTTPRedirectHandler):
        def redirect_request(self,*args,**kwargs): return None
    try:
        with build_opener(NoRedirect()).open(req,timeout=15) as result:
            return json.load(result)
    except HTTPError as e:
        try: detail=json.loads(e.read(2000)).get("detail")
        except Exception: detail=None
        raise RuntimeError(f"HTTP {e.code}: {detail or 'request failed'}") from None
    except URLError:
        raise RuntimeError("PN service unreachable") from None

@server.tool(annotations=ToolAnnotations(readOnlyHint=True))
def lookup() -> dict:
    """List valid categories, types and supplier IDs."""
    return call("/lookups")

@server.tool(annotations=ToolAnnotations(readOnlyHint=True))
def search_parts(q:str,limit:int=20)->dict:
    """Search existing PN by code, description or supplier code."""
    return call("/parts/search?"+urlencode({"q":q,"limit":limit}))

@server.tool(annotations=ToolAnnotations(readOnlyHint=True))
def get_part(pn:str)->dict:
    """Read exact PN metadata."""
    return call("/parts/"+quote(pn,safe=""))

if write_enabled:
    @server.tool(annotations=ToolAnnotations(destructiveHint=False,idempotentHint=True,readOnlyHint=False))
    def create_draft_part(data:dict, idempotency_key:str, confirm_write:bool=False)->dict:
        """Create ONE draft PN only after explicit user approval; reuse same idempotency key on retry. Lookup/search prior to creation."""
        if confirm_write is not True: raise ValueError("Explicit user approval required")
        return call("/parts",body=data,key=idempotency_key)

    @server.tool(annotations=ToolAnnotations(destructiveHint=False,idempotentHint=True,readOnlyHint=False))
    def create_draft_revision(pn:str,data:dict,idempotency_key:str,confirm_write:bool=False)->dict:
        """Create ONE draft revision of existing PN with optional new_val; no BOM copy by default. Explicit user approval required."""
        if confirm_write is not True: raise ValueError("Explicit user approval required")
        return call("/parts/"+quote(pn,safe="")+"/revisions",body=data,key=idempotency_key)

if __name__=="__main__":
    server.run(transport="stdio")
