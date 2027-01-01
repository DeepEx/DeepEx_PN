"""MCP over existing trusted SSH transport, without network-visible bearer tokens.
Only fixed server/container commands; user inputs sent as JSON on stdin.
"""
import json, os, re, shlex, subprocess
import pn_mcp

REMOTE = r'''
import json, os, re, sys, urllib.request as u, urllib.error as e
request=json.load(sys.stdin)
path=request['path']; body=request.get('body'); key=request.get('key')
if body is None:
    if not (path=='/lookups' or path.startswith('/parts/search?') or re.fullmatch(r'/parts/[A-Za-z0-9%._~-]+',path)): raise ValueError('unsupported read route')
else:
    if not (path=='/parts' or re.fullmatch(r'/parts/[A-Za-z0-9%._~-]+/revisions',path)) or not key: raise ValueError('unsupported write route')
secret=os.environ.get('DEEPEX_PN_API_TOKEN' if body is None else 'DEEPEX_PN_WRITE_TOKEN','')
if not secret: raise ValueError('credential not enabled')
headers={'Authorization':'Bearer '+secret,'Accept':'application/json'}
if body is not None: headers.update({'Content-Type':'application/json','Idempotency-Key':key})
class NoRedirect(u.HTTPRedirectHandler):
    def redirect_request(self,*a,**kw): return None
req=u.Request('http://127.0.0.1:8000/api/v1'+path,data=None if body is None else json.dumps(body).encode(),headers=headers)
try:
    with u.build_opener(NoRedirect()).open(req,timeout=15) as result: print(json.dumps({'status':result.status,'result':json.load(result)}))
except e.HTTPError as ex:
    try: detail=json.loads(ex.read(2000)).get('detail')
    except Exception: detail=None
    print(json.dumps({'status':ex.code,'detail':detail}))
'''

def call(path, *, body=None, key=None):
    if body is not None and (not pn_mcp.write_enabled or not key): raise ValueError('Write not enabled / idempotency key missing')
    container=os.environ.get('DEEPEX_PN_SSH_CONTAINER','deepex_pn_app')
    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]*',container): raise ValueError('Invalid container name')
    host=os.environ.get('DEEPEX_PN_SSH_HOST','')
    if not re.fullmatch(r'(?:[A-Za-z0-9_][A-Za-z0-9_.-]*@)?[A-Za-z0-9][A-Za-z0-9_.-]*',host): raise ValueError('Configure DEEPEX_PN_SSH_HOST')
    docker=os.environ.get('DEEPEX_PN_SSH_DOCKER','docker')
    if not re.fullmatch(r'(?:/[A-Za-z0-9_.-]+)*/[A-Za-z0-9_.-]+|docker',docker): raise ValueError('Invalid Docker executable path')
    keyfile=os.environ.get('DEEPEX_PN_SSH_KEYFILE')
    if not keyfile: raise ValueError('Configure DEEPEX_PN_SSH_KEYFILE')
    remote=shlex.quote(docker)+' exec -i '+shlex.quote(container)+' python -c '+shlex.quote(REMOTE)
    cmd=['ssh','-i',keyfile,'-o','IdentitiesOnly=yes','-o','BatchMode=yes','-o','StrictHostKeyChecking=yes','-o','ConnectTimeout=8',host,remote]
    proc=subprocess.run(cmd,input=json.dumps({'path':path,'body':body,'key':key}),text=True,capture_output=True,timeout=30)
    if proc.returncode: raise RuntimeError('SSH PN service unavailable (verify host key and configured key)')
    response=json.loads(proc.stdout)
    if response['status']!=200: raise RuntimeError(f"HTTP {response['status']}: {response.get('detail') or 'request failed'}")
    return response['result']

if __name__=='__main__':
    pn_mcp.call=call
    pn_mcp.server.run(transport='stdio')
