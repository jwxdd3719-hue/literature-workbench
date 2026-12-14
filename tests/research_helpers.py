from app.main import API

def topic(client,name):
    url=API+"/research"
    view=client.get(url).json()
    result=client.post(url,json=dict(action="publish",version=view["version"],session=view["session"],
                                     rows=[{"path":["测试领域",name]}]))
    assert result.status_code==200,result.text
    return next(n for n in client.get(url).json()["nodes"] if n["name"]==name)

def assign_topic(client,paper,key):
    url=API+"/research"
    view=client.get(url).json()
    current=client.get(f"{API}/papers/{paper}").json()["research"]
    result=client.post(url,json=dict(action="assign",version=view["version"],session=view["session"],paper=paper,
                                     rev=current["rev"],links=[dict(topic=key,role="core")]))
    assert result.status_code==200,result.text
