from __future__ import annotations

import json

import httpx
import pytest
from pydantic import SecretStr

from perennial_agent.config import EmbeddingConfig, MemoryConfig
from perennial_agent.errors import ConfigurationError, IndexUnavailable, ProtocolError
from perennial_agent.qdrant import QdrantIndex


@pytest.mark.parametrize("version", ["1.19.9", "1.0.0", "garbled"])
async def test_requires_native_bm25_version(version):
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200, json={"version":version}))) as client:
        with pytest.raises(ConfigurationError):
            await QdrantIndex(MemoryConfig(), EmbeddingConfig(), client).initialize()


async def test_initialize_collection_and_scoring_indexes():
    embedding = EmbeddingConfig(dimensions=4)
    requests = []
    exists = False
    def handle(req):
        nonlocal exists
        body = json.loads(req.content) if req.content else None
        requests.append((req.method, req.url.path, body))
        if req.url.path == "/":
            return httpx.Response(200, json={"version":"1.20.0"})
        if req.method == "GET":
            if not exists:
                return httpx.Response(404)
            return httpx.Response(200, json={"result":{"config":{"params":{"vectors":{embedding.vector_name:{"size":4,"distance":"Cosine"}}}},"payload_schema":{}}})
        if req.method == "PUT" and not req.url.path.endswith("/index"):
            exists=True
        return httpx.Response(200, json={"result":True})
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        index = QdrantIndex(MemoryConfig(), embedding, client)
        await index.initialize()
        fields = {body["field_name"]:body["field_schema"] for method,path,body in requests if path.endswith("/index")}
        assert fields["text"]["scoring"] is True
        assert fields["conversation_id"]["is_tenant"] is True
        assert len(fields) == 4
        await index.close()
        assert not client.is_closed


@pytest.mark.parametrize("change", ["vector_size","vector_name","text_type","missing_scoring"])
async def test_rejects_incompatible_existing_collection(change):
    embedding=EmbeddingConfig(dimensions=4)
    vectors={embedding.vector_name:{"size":4,"distance":"Cosine"}}
    schema={"text":{"data_type":"text","params":{"scoring":True}}}
    if change == "vector_size":
        vectors[embedding.vector_name]["size"]=8
    elif change == "vector_name":
        vectors={"other":{"size":4,"distance":"Cosine"}}
    elif change == "text_type":
        schema["text"]["data_type"]="keyword"
    else:
        schema["text"]["params"]={}
    def handle(req):
        if req.url.path == "/":
            return httpx.Response(200, json={"version":"1.20.0"})
        return httpx.Response(200, json={"result":{"config":{"params":{"vectors":vectors}},"payload_schema":schema}})
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        with pytest.raises(ConfigurationError):
            await QdrantIndex(MemoryConfig(), embedding, client).initialize()


@pytest.mark.parametrize("mode,vector", [("bm25",None),("hybrid",[1,0]),("semantic",[1,0]),("hybrid",None)])
async def test_search_scopes_all_branches_and_native_text_query(mode,vector):
    bodies=[]
    def handle(req):
        bodies.append(json.loads(req.content))
        return httpx.Response(200, json={"result":{"points":[{"id":"point","score":1,"payload":{"conversation_id":"a"}}]}})
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        index=QdrantIndex(MemoryConfig(), EmbeddingConfig(dimensions=2), client)
        points=await index.search([("a",None)],"needle",vector=vector,mode=mode,include_reasoning=False,limit=5)
        assert len(points)==1
        body=bodies[0]
        scope={"should":[{"must":[{"key":"conversation_id","match":{"value":"a"}}]}],
               "must_not":[{"key":"channel","match":{"value":"reasoning"}}]}
        assert body["filter"]==scope
        if mode=="hybrid" and vector:
            assert body["query"]=={"fusion":"rrf"}
            assert all(branch["filter"]==scope for branch in body["prefetch"])
            assert body["prefetch"][0]["query"]=={"text":"needle"}
            assert body["prefetch"][1]["using"]==index.vector_name
        elif mode=="semantic":
            assert body["query"]==vector
        else:
            assert body["query"]=={"text":"needle"} and body["using"]=="text"


async def test_defense_in_depth_rejects_foreign_search_result():
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda req: httpx.Response(200,json={"result":{"points":[{"payload":{"conversation_id":"other"}}]}}))) as client:
        with pytest.raises(ProtocolError):
            await QdrantIndex(MemoryConfig(), EmbeddingConfig(),client).search([("a",None)],"secret",vector=None,mode="bm25",include_reasoning=True,limit=2)


async def test_lexical_upsert_and_delete_scoped():
    seen=[]
    def handle(req):
        seen.append((req,json.loads(req.content)))
        return httpx.Response(200,json={"result":True})
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        index=QdrantIndex(MemoryConfig(qdrant_api_key=SecretStr("key")),EmbeddingConfig(),client)
        chunk={"id":"p","conversation_id":"a","message_id":1,"channel":"content","ordinal":0,"start_char":0,"end_char":3,"text":"abc"}
        await index.upsert_lexical("a",[chunk])
        assert seen[0][1]["points"][0]["vector"]=={}
        assert seen[0][0].url.query==b"wait=true"
        assert seen[0][0].headers["api-key"]=="key"
        await index.delete("a",["p"])
        conditions=seen[1][1]["filter"]["must"]
        assert {"key":"conversation_id","match":{"value":"a"}} in conditions
        assert {"has_id":["p"]} in conditions
        with pytest.raises(ProtocolError):
            await index.upsert_lexical("other",[chunk])
        await index.upsert_lexical("a",[])
        await index.delete("a",[])
        assert len(seen)==2


@pytest.mark.parametrize("owner", ["a", "other", None])
async def test_dense_is_update_only_and_checks_ownership(owner):
    seen=[]
    def handle(req):
        seen.append(req)
        if req.method=="POST":
            return httpx.Response(200,json={"result":[{"id":"p","payload":{"conversation_id":owner}}] if owner else []})
        return httpx.Response(200,json={"result":True})
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        index=QdrantIndex(MemoryConfig(),EmbeddingConfig(dimensions=2),client)
        if owner=="a":
            await index.update_dense("a","p",[1,0])
            assert seen[-1].url.path.endswith("/points/vectors")
            assert "payload" not in json.loads(seen[-1].content)["points"][0]
        else:
            with pytest.raises(ProtocolError):
                await index.update_dense("a","p",[1,0])
            assert len(seen)==1


async def test_scroll_scoped_pagination():
    bodies=[]
    def handle(req):
        body=json.loads(req.content)
        bodies.append(body)
        return httpx.Response(200,json={"result":{"points":[{"id":"two" if body.get("offset") else "one"}],"next_page_offset":None if body.get("offset") else "next"}})
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        index=QdrantIndex(MemoryConfig(),EmbeddingConfig(),client)
        assert await index.point_ids("a")=={"one","two"}
        assert bodies[1]["offset"]=="next"
        assert bodies[0]["filter"]==bodies[1]["filter"]==index.scope("a")


@pytest.mark.parametrize("status", [400,401,503])
async def test_http_errors(status):
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(status,text="do not leak contents"))) as client:
        with pytest.raises(IndexUnavailable):
            await QdrantIndex(MemoryConfig(),EmbeddingConfig(),client).initialize()


async def test_malformed_json():
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200,text="oops"))) as client:
        with pytest.raises(ProtocolError):
            await QdrantIndex(MemoryConfig(),EmbeddingConfig(),client).initialize()
