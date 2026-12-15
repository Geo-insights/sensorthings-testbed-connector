import json,sys,time,urllib.request,urllib.parse,statistics as st,subprocess
B='http://127.0.0.1:58780/FROST-Server/v1.1'
db=sys.argv[1]
def call(m,p,body=None,to=90):
    u=(p if p.startswith('http') else B+p).replace('//localhost:','//127.0.0.1:')
    u=urllib.parse.quote(u,safe=":/?&=$()',;%@+")
    r=urllib.request.Request(u,method=m,data=None if body is None else json.dumps(body).encode(),headers={'Content-Type':'application/json'})
    t=time.time()
    try:
        with urllib.request.urlopen(r,timeout=to) as x: s,h,b=x.status,x.headers,x.read()
    except urllib.error.HTTPError as e: s,h,b=e.code,e.headers,e.read()
    ms=(time.time()-t)*1000
    try: j=json.loads(b) if b else None
    except Exception: j=b[:200]
    return s,h.get('Location'),j,ms
def sql(q):
    r=subprocess.run(['docker','exec','gi-lasting-db','psql','-X','-At','-U','sta','-d',db,'-c',q],capture_output=True,text=True)
    return (r.stdout+r.stderr).strip()
def rng(ds): return sql(f'select "PHENOMENON_TIME_START" at time zone \'utc\',"PHENOMENON_TIME_END" at time zone \'utc\' from "DATASTREAMS" where "ID"={ds}')
def show(n,s,x=''): print(f'{n:46s} {s} {x}',flush=True)
P={"sensor_id":"x","observed_property":"air_temperature"}
def dsnew():
    s,l,_,_=call('POST','/Datastreams',{"name":"t","description":"d","observationType":"http://www.opengis.net/def/observationType/OGC-OM/2.0/OM_Measurement","unitOfMeasurement":{"name":"u","symbol":"u","definition":"u"},"Thing":{"@iot.id":1},"Sensor":{"@iot.id":1},"ObservedProperty":{"@iot.id":1}})
    return s,int(l.split('(')[-1].strip(')')) if l else None
s,ds=dsnew(); show('POST Datastream',s,ds)
s,l,j,ms=call('POST','/Observations',{"phenomenonTime":"2026-12-12T12:00:00Z","result":1.5,"resultQuality":["good"],"parameters":P,"Datastream":{"@iot.id":ds}}); show('POST Observation',s,f'{l} {j if s>=300 else ""} {ms:.0f}ms'); o1=l
s,l2,j,ms=call('POST','/Observations',{"result":2.5,"Datastream":{"@iot.id":ds}}); show('POST without phenomenonTime (server now)',s,l2 if s<300 else j)
if s<300: call('DELETE',l2)
s,l3,j,ms=call('POST','/Observations',{"phenomenonTime":"2026-11-20T08:00:00Z","result":0.5,"Datastream":{"@iot.id":ds}}); show('POST past time (3 weeks back)',s,f'{l3 if s<300 else j} {ms:.0f}ms'); show('  range',rng(ds))
s,l4,j,ms=call('POST','/Observations',{"phenomenonTime":"2025-03-01T08:00:00Z","result":0.1,"Datastream":{"@iot.id":ds}}); show('POST far past (no partition yet)',s,f'{l4 if s<300 else j} {ms:.0f}ms'); show('  range',rng(ds))
s,_,j,ms=call('POST','/CreateObservations',[{"Datastream":{"@iot.id":ds},"components":["phenomenonTime","result","resultQuality","parameters"],"dataArray":[[f"2026-12-12T13:{i%60:02d}:{i//60:02d}Z",i/10,["good"],P] for i in range(500)]}]); show('CreateObservations 500',s,f'{len(j)} ids, errors={sum(str(x).startswith("error") for x in j)} {ms:.0f}ms')
r=[]
for k in range(8):
    body=[{"Datastream":{"@iot.id":d},"components":["phenomenonTime","result","resultQuality","parameters"],"dataArray":[[f"2026-12-12T23:59:{30+k:02d}Z",d/10,["good"],P]]} for d in range(1,501)]
    s,_,j,ms=call('POST','/CreateObservations',body); r.append(ms)
show('CreateObservations 500 ds x1 (SC shape), median',s,f'{st.median(r):.0f}ms errors={sum(str(x).startswith("error") for x in j)}')
if o1:
    s,_,j,ms=call('GET',o1); show('GET Observations(id)',s,f'{j.get("result")} {ms:.0f}ms')
    s,_,j,ms=call('PATCH',o1,{"result":9.9}); show('PATCH Observations(id)',s,f'{j if s>=300 else ""} {ms:.0f}ms')
s,_,j,ms=call('GET','/Observations(4242)'); show('GET old Observations(4242)',s,f'{ms:.0f}ms')
def lat(n,p,k=9,f=lambda j:''):
    a=[call('GET',p) for _ in range(k)]; show(n,a[0][0],f'first {a[0][3]:.0f}ms median {st.median(x[3] for x in a):.0f}ms {f(a[-1][2]) if a[0][0]==200 else str(a[0][2])[:200]}')
n=lambda j:f'n={len(j["value"])} count={j.get("@iot.count")}'
lat('newest per ds, 100 ds $expand','/Datastreams?$top=100&$orderby=id asc&$expand=Observations($select=phenomenonTime,result;$orderby=phenomenonTime desc;$top=1)',f=lambda j:f'{n(j)} with obs={sum(1 for d in j["value"] if d["Observations"])}')
lat('newest per ds, 500 ds $expand + parameters','/Datastreams?$top=500&$orderby=id asc&$expand=Observations($select=phenomenonTime,parameters;$orderby=phenomenonTime desc;$top=1)',5,f=lambda j:f'{n(j)} with obs={sum(1 for d in j["value"] if d["Observations"])}')
lat('newest 1 of ds','/Datastreams(150)/Observations?$orderby=phenomenonTime desc&$top=1',f=n)
lat('newest 1 of ds, with lower bound 7 d','/Datastreams(150)/Observations?$orderby=phenomenonTime desc&$top=1&$filter=phenomenonTime gt 2026-12-06T00:00:00Z',f=n)
lat('time range 30 d, top 1000, orderby',"/Datastreams(151)/Observations?$filter=phenomenonTime ge 2026-11-13T00:00:00Z and phenomenonTime lt 2026-12-13T00:00:00Z&$orderby=phenomenonTime desc&$top=1000",5,f=n)
lat('time range 1 d + $count',"/Datastreams(152)/Observations?$filter=phenomenonTime ge 2026-11-20T00:00:00Z and phenomenonTime lt 2026-11-21T00:00:00Z&$orderby=phenomenonTime asc&$top=1000&$count=true",5,f=n)
lat('$count of one ds','/Datastreams(153)/Observations?$count=true&$top=0',3,f=n)
lat('/Observations?$top=10 (no filter, default order)','/Observations?$top=10',3,f=n)
lat('/Observations?$orderby=phenomenonTime desc&$top=10','/Observations?$orderby=phenomenonTime desc&$top=10',1,f=n)
lat('/Observations?$orderby=@iot.id desc','/Observations?$orderby=id desc&$top=10',1,f=n)
t=time.time(); tot=0; p="/Datastreams(154)/Observations?$select=phenomenonTime,result&$filter=phenomenonTime ge 2026-11-13T00:00:00Z&$orderby=phenomenonTime desc&$top=1000"; pg=0
while p:
    s,_,j,_=call('GET',p); tot+=len(j['value']); pg+=1; p=j.get('@iot.nextLink')
    if p: p=urllib.parse.unquote(p)
show('30 d of one ds, all pages',s,f'{tot} rows, {pg} pages, {(time.time()-t)*1000:.0f}ms')
if l4: s,_,j,_=call('DELETE',l4); show('DELETE far-past Observation',s); show('  range',rng(ds))
if l3: s,_,j,_=call('DELETE',l3); show('DELETE past Observation',s,j or ''); show('  range',rng(ds))
s,_,j,ms=call('DELETE',f'/Datastreams({ds})'); show('DELETE small Datastream',s,f'{ms:.0f}ms left={sql(f"""select count(*) from "OBSERVATIONS" where "DATASTREAM_ID"={ds}""")}')
s,_,j,ms=call('DELETE','/Datastreams(299)'); show('DELETE Datastream with 16.6 k rows',s,f'{str(j)[:200] if s>=300 else ""} {ms:.0f}ms left={sql("""select count(*) from "OBSERVATIONS" where "DATASTREAM_ID"=299""")}')
