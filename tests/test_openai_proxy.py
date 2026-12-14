import asyncio
from dataclasses import replace
import urllib.request

import httpx
import pytest

from app.config import Settings
from app.model_client import ModelClient

LOCAL = "http://127.0.0.1:17891"


@pytest.mark.parametrize("proxy,bypass,official,expected", [
    (LOCAL,False,True,LOCAL), (LOCAL,True,True,None), (LOCAL,False,False,None),
    ("http://remote.invalid:8888",False,True,None), ("",False,True,None),
    ("http://127.0.0.1:99999",False,True,None),
])
def test_route_by_resolved_connection(tmp_path,monkeypatch,proxy,bypass,official,expected):
    monkeypatch.setattr(urllib.request,"getproxies",lambda:{"https":proxy})
    monkeypatch.setattr(urllib.request,"proxy_bypass",lambda host:bypass)
    calls = []
    async def fake(self,url,**kwargs):
        calls.append((self.route,url))
        return httpx.Response(200)
    original = httpx.AsyncClient
    class Stub(original):
        def __init__(self,**kwargs):
            self.route=kwargs.get("proxy")
            assert not kwargs["trust_env"] and not kwargs["follow_redirects"]
            super().__init__(**kwargs)
        post=fake
    monkeypatch.setattr(httpx,"AsyncClient",Stub)
    async def run():
        initial=Settings(tmp_path,model_base_url="https://test.invalid/v1")
        settings=replace(initial,model_base_url="https://api.openai.com/v1") if official else initial
        client=ModelClient(initial)
        try:
            await client._send(settings,{},True)
            await client._send(initial,{},True)
        finally:
            await client.close()
        assert calls==[(expected,settings.model_base_url+"/chat/completions"),(None,initial.model_base_url+"/chat/completions")]
    asyncio.run(run())


def test_injected_transport_stays_offline(tmp_path,monkeypatch):
    monkeypatch.setattr(urllib.request,"getproxies",lambda:pytest.fail("unexpected proxy lookup"))
    async def run():
        settings=Settings(tmp_path,model_base_url="https://api.openai.com/v1")
        client=ModelClient(settings,httpx.MockTransport(lambda req:httpx.Response(200)))
        try:
            assert (await client._send(settings,{})).status_code==200
        finally:
            await client.close()
    asyncio.run(run())
