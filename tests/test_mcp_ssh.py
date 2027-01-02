import json
from types import SimpleNamespace
import pytest
import pn_mcp_ssh as ssh


def test_ssh_adapter_uses_generic_config_and_stdin(monkeypatch):
    monkeypatch.setenv('DEEPEX_PN_SSH_HOST','qa@service.example')
    monkeypatch.setenv('DEEPEX_PN_SSH_KEYFILE','synthetic-key')
    monkeypatch.setenv('DEEPEX_PN_SSH_CONTAINER','test-pn')
    monkeypatch.setenv('DEEPEX_PN_SSH_DOCKER','/opt/docker/bin/docker')
    def run(cmd, **kwargs):
        assert cmd[-2]=='qa@service.example'
        assert cmd[-1].startswith('/opt/docker/bin/docker exec -i test-pn python -c ')
        assert 'query-marker' not in cmd[-1]
        assert json.loads(kwargs['input'])=={'path':'/parts/search?q=query-marker','body':None,'key':None}
        return SimpleNamespace(returncode=0,stdout='{"status":200,"result":{"items":[]}}')
    monkeypatch.setattr(ssh.subprocess,'run',run)
    assert ssh.call('/parts/search?q=query-marker')=={'items':[]}


def test_ssh_adapter_fail_closed(monkeypatch):
    monkeypatch.setattr(ssh.pn_mcp,'write_enabled',False)
    with pytest.raises(ValueError): ssh.call('/parts',body={},key='some-key')
    monkeypatch.setenv('DEEPEX_PN_SSH_HOST','-oProxyCommand=bad')
    with pytest.raises(ValueError): ssh.call('/lookups')
    monkeypatch.setenv('DEEPEX_PN_SSH_HOST','service.example')
    monkeypatch.setenv('DEEPEX_PN_SSH_DOCKER','docker; command')
    with pytest.raises(ValueError): ssh.call('/lookups')
