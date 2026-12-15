import json, math, os, heapq, time, urllib.request, urllib.parse, gzip
from collections import deque
from flask import Flask, request, jsonify, send_from_directory

app=Flask(__name__,static_folder='../static')
ROOT=os.path.dirname(os.path.dirname(__file__))
BBOX=(23.778,90.335,23.840,90.405)
_CACHE={'when':0,'data':None}
SNAPSHOT=os.path.join(ROOT,'data','mirpur_roads.json.gz')

def read_snapshot():
    if not os.path.isfile(SNAPSHOT):return None
    with gzip.open(SNAPSHOT,'rt',encoding='utf-8') as stream:
        graph=json.load(stream)
    if not isinstance(graph.get('nodes'),dict) or not isinstance(graph.get('edges'),dict) or len(graph['nodes'])<100:
        raise ValueError('Bundled road snapshot is invalid')
    graph['source']='OpenStreetMap snapshot (bundled; not live traffic)'
    return graph



def simulated_fallback_graph():
    """Clearly labelled, connected demonstration graph; NOT actual OSM road geometry.

    Used only when an OSM snapshot is missing and the provider cannot respond.
    Coordinates lie inside the Mirpur study area; straight grid edges are synthetic.
    """
    size=32
    south,west,north,east=BBOX
    nodes={}; edges={}
    for i in range(size):
        for j in range(size):
            ident=f"sim-{i}-{j}"
            nodes[ident]=[round(south+(north-south)*i/(size-1),7),
                          round(west+(east-west)*j/(size-1),7)]
    for i in range(size):
        for j in range(size):
            a=f"sim-{i}-{j}"
            for ni,nj in ((i-1,j),(i+1,j),(i,j-1),(i,j+1)):
                if 0<=ni<size and 0<=nj<size:
                    b=f"sim-{ni}-{nj}"
                    edges.setdefault(a,[]).append([b,round(distance(nodes[a],nodes[b]),6),
                                                   'residential','SIMULATED LINK'])
    return {'nodes':nodes,'edges':edges,'ways':size*(size-1)*2,
            'source':'SIMULATED FALLBACK GRID — not real roads; no OSM routing accuracy',
            'updated':int(time.time()),'simulated':True}

@app.get('/')
def home():return send_from_directory(os.path.join(ROOT,'static'),'index.html')

def distance(a,b):
    lat1,lon1=a;lat2,lon2=b;r=6371.0
    p1,p2=math.radians(lat1),math.radians(lat2)
    v=math.sin((p2-p1)/2)**2+math.cos(p1)*math.cos(p2)*math.sin(math.radians(lon2-lon1)/2)**2
    return 2*r*math.asin(min(1,math.sqrt(v)))

def fetch_roads():
    # Use repository-backed road data first: Vercel instances have independent ephemeral memory.
    if _CACHE['data'] and (_CACHE['data'].get('source','').startswith('OpenStreetMap snapshot') or time.time()-_CACHE['when']<3600):
        return _CACHE['data']
    snapshot=read_snapshot()
    if snapshot is not None:
        _CACHE.update({'when':time.time(),'data':snapshot})
        return snapshot
    s,w,n,e=BBOX
    q=f'''[out:json][timeout:24];(way["highway"~"^(motorway|trunk|primary|secondary|tertiary|residential|unclassified|living_street|service|primary_link|secondary_link|tertiary_link)$"]({s},{w},{n},{e}););out geom;'''
    errors=[]
    for host in ['https://overpass.kumi.systems/api/interpreter','https://overpass-api.de/api/interpreter']:
        try:
            payload=urllib.parse.urlencode({'data':q}).encode()
            req=urllib.request.Request(host,data=payload,headers={'User-Agent':'MirpurRouteLab/1.0 (educational mapping application)','Content-Type':'application/x-www-form-urlencoded'})
            with urllib.request.urlopen(req,timeout=3) as resp: raw=json.load(resp)
            nodes={}; edges={}; ways=[]
            for way in raw.get('elements',[]):
                if way.get('type')!='way' or len(way.get('geometry',[]))<2:continue
                ids=way['nodes'];geo=way['geometry']; tags=way.get('tags',{}); kind=tags.get('highway','residential');oneway=tags.get('oneway') in ('yes','1','true') or tags.get('junction')=='roundabout'
                if tags.get('oneway')=='-1': ids=list(reversed(ids));geo=list(reversed(geo));oneway=True
                for nid,point in zip(ids,geo):nodes[str(nid)]=[point['lat'],point['lon']]
                ways.append({'ids':[str(x) for x in ids],'kind':kind,'name':tags.get('name','Unnamed road'),'oneway':oneway})
            for way in ways:
                ids=way['ids']
                for a,b in zip(ids,ids[1:]):
                    if a==b:continue
                    d=distance(nodes[a],nodes[b]);
                    if d==0:continue
                    edges.setdefault(a,[]).append([b,round(d,6),way['kind'],way['name']])
                    if not way['oneway']:edges.setdefault(b,[]).append([a,round(d,6),way['kind'],way['name']])
            graph={'nodes':nodes,'edges':edges,'ways':len(ways),'source':'OpenStreetMap / Overpass API','updated':int(time.time())}
            if len(nodes)<100:raise RuntimeError('Road network response too small')
            _CACHE.update({'when':time.time(),'data':graph});return graph
        except Exception as ex:errors.append(str(ex)[:120])
    # Do not leave the entire application broken when Overpass is unavailable.
    # This fallback is pedagogical only; it must never be described as real roads.
    fallback=simulated_fallback_graph()
    _CACHE.update({'when':time.time(),'data':fallback})
    return fallback

@app.get('/api/graph')
def graph():
    try:
        g=fetch_roads();return jsonify({'nodes':g['nodes'],'edgeCount':sum(map(len,g['edges'].values())),'ways':g['ways'],'source':g['source'],'updated':g['updated'],'simulated':g.get('simulated',False)})
    except Exception as ex:return jsonify({'error':str(ex)}),503

from api.search import route_search, haversine
def scenario_kwargs(p):
    return dict(incident=p.get('incident','rescue'),time_of_day=p.get('time_of_day','midday'),weather=p.get('weather','winter'),priority=p.get('priority','balanced'),vehicle=p.get('vehicle','ambulance'))


@app.post('/api/route')
def route():
    try:
        p=request.get_json(force=True);g=fetch_roads();nodes=g['nodes']
        def nearest(pos):return min(nodes,key=lambda k:distance(pos,nodes[k]))
        start=nearest(p['start']);end=nearest(p['end']);blocks=[]
        for item in p.get('blocks',[])[:30]:
            near=nearest(item);blocks.extend(frozenset((near,v)) for v,*_ in g['edges'].get(near,[]))
        result=route_search(g,start,end,p.get('algorithm','astar'),p.get('mode','weighted'),min(3,max(0,float(p.get('traffic',0.6)))),min(3,max(0,float(p.get('risk',0.5)))),set(blocks),min(5,max(1,float(p.get('weight',1.5)))),min(500,max(1,int(p.get('depth',60)))),min(300,max(1,int(p.get('beam',25)))),**scenario_kwargs(p))
        result['trace_coordinates']=[{'node':nodes[step['node']],'node_id':step['node'],'frontier':[nodes[u] for u in step['frontier'] if u in nodes],'g':step.get('g'),'h':step.get('h'),'f':step.get('f'),'formula':step.get('formula'),'algorithm':step.get('algorithm'),'weight':step.get('weight')} for step in result.get('trace',[])];result.pop('trace',None);result['coordinates']=[nodes[x] for x in result.get('path',[])];result['explored_coordinates']=[nodes[x] for x in result.get('explored',[])];result['snapped_start']=nodes[start];result['snapped_end']=nodes[end];result['graph_nodes']=len(nodes);result['graph_source']=g['source'];result['simulated']=g.get('simulated',False);return jsonify(result)
    except Exception as ex:return jsonify({'error':str(ex)}),400

@app.get('/api/health')
def health():return jsonify({'ok':True,'region':'Mirpur, Dhaka','graph_cached':bool(_CACHE['data']),'snapshot_available':os.path.isfile(SNAPSHOT),'data_source':_CACHE['data'].get('source') if _CACHE['data'] else None})


# ADVERSARIAL_PATCH_V1
from api.adversarial import register as register_adversarial
register_adversarial(app, fetch_roads)



# Lab 4: standalone relief optimizer; existing routes are unchanged.
@app.get('/lab4')
def lab4_relief_optimizer():
    from flask import send_from_directory
    from pathlib import Path
    return send_from_directory(str(Path(__file__).resolve().parent.parent / 'static'), 'metaheuristics.html')

if __name__=='__main__':app.run(debug=True,port=5000)

@app.post('/api/compare')
def compare():
    try:
        p=request.get_json(force=True);g=fetch_roads();nodes=g['nodes']
        nearest=lambda xy:min(nodes,key=lambda k:distance(xy,nodes[k]))
        start=nearest(p['start']);goal=nearest(p['end']);blocked=set()
        for item in p.get('blocks',[])[:30]:
            u=nearest(item);blocked.update(frozenset((u,v)) for v,*_ in g['edges'].get(u,[]))
        opts={'mode':p.get('mode','weighted'),'traffic':min(3,max(0,float(p.get('traffic',.6)))),'risk':min(3,max(0,float(p.get('risk',.5)))),'blocked':blocked,'depth':min(500,max(1,int(p.get('depth',60)))),'beam':min(300,max(1,int(p.get('beam',25)))),'weight':min(5,max(1,float(p.get('weight',1.5)))),**scenario_kwargs(p)}
        rows=[]
        for alg in ('bfs','dfs','dls','ids','ucs','bidirectional','greedy','astar','weighted','beam'):
            r=route_search(g,start,goal,algorithm=alg,**opts)
            rows.append({k:r[k] for k in ('algorithm','expanded','distance','cost','eta_minutes','runtime_ms','frontier_peak','steps','optimality')})
        return jsonify({'results':rows,'graph_nodes':len(nodes),'graph_source':g['source'],'start':nodes[start],'end':nodes[goal]})
    except Exception as ex:return jsonify({'error':str(ex)}),400

@app.post('/api/experiment')
def experiment():
    try:
        p=request.get_json(force=True);g=fetch_roads();nodes=g['nodes'];nearest=lambda xy:min(nodes,key=lambda k:distance(xy,nodes[k]))
        start=nearest(p['start']);goal=nearest(p['end']);rows=[]
        blocked=set()
        for item in p.get('blocks',[])[:30]:
            u=nearest(item);blocked.update(frozenset((u,v)) for v,*_ in g['edges'].get(u,[]))
        # Reproducible induced subgraphs around endpoints using a deterministic spatial ranking.
        requested=min(10000,max(10,int(p.get('node_count',3000))))
        for size in dict.fromkeys((requested,100,500)):
            scored=sorted(nodes,key=lambda u:(distance(nodes[u],nodes[start])+distance(nodes[u],nodes[goal]),str(u)))
            allowed=set(scored[:size])|{start,goal}
            for alg in ('bfs','ucs','astar','greedy'):
                r=route_search(g,start,goal,algorithm=alg,mode=p.get('mode','weighted'),traffic=float(p.get('traffic',.6)),risk=float(p.get('risk',.5)),blocked=blocked,allowed=allowed,**scenario_kwargs(p))
                rows.append({'graph_size':len(allowed),'algorithm':alg,'distance':r['distance'],'cost':r['cost'],'eta_minutes':r['eta_minutes'],'expanded':r['expanded'],'runtime_ms':r['runtime_ms']})
        return jsonify({'results':rows,'method':'Deterministic top-N geographic induced subgraph containing both selected endpoints. Disconnection is possible; null cost means no route. Timings are server runtime per run, not benchmark averages.','graph_nodes':len(nodes),'graph_source':g['source']})
    except Exception as ex:return jsonify({'error':str(ex)}),400


@app.post('/api/benchmark-graphs')
def benchmark_graphs():
    """Repeatable graph benchmark on a connected sample of real OSM road vertices."""
    try:
        p=request.get_json(force=True) or {}
        g=fetch_roads();nodes=g['nodes'];edges=g['edges']
        count=min(10000,max(10,int(p.get('node_count',3000))))
        objective=p.get('benchmark_objective','composite')
        if objective not in ('distance','time','safety','composite'):
            return jsonify({'error':'Invalid benchmark objective'}),400
        coords=p.get('start',[23.8069,90.3687]); anchor=min(nodes,key=lambda k:distance(coords,nodes[k]))
        # Directed traversability preserved; BFS reachable vertex sampling, not random disconnected points.
        queue=deque([anchor]);allowed={anchor};order=[anchor]
        while queue and len(allowed)<count:
            u=queue.popleft()
            for v,*_ in edges.get(u,[]):
                if v in nodes and v not in allowed:
                    allowed.add(v);order.append(v);queue.append(v)
                    if len(allowed)>=count:break
        if len(order)<10:raise ValueError('Insufficient connected roads for this sample')
        # Choose a repeatable reachable pair: the anchor and the most distant in-sample vertex.
        goal=max(order,key=lambda x:distance(nodes[anchor],nodes[x]))
        algorithms=('bfs','dfs','dls','ids','ucs','bidirectional','greedy','astar','weighted','beam')
        levels=(('Low',.15),('Medium',.45),('High',.85))
        rows=[]
        for alg in algorithms:
            for label,traffic in levels:
                r=route_search(g,anchor,goal,algorithm=alg,mode=objective,
                     traffic=traffic,risk=float(p.get('risk',.5)),allowed=allowed,
                     depth=min(12,max(1,int(p.get('depth',12)))),
                     beam=min(300,max(1,int(p.get('beam',25)))),
                     weight=min(5,max(1,float(p.get('weight',1.5)))),
                     **scenario_kwargs(p))
                # Transparent derived scores from returned route/segment data.
                seg=r.get('segments',[])
                risk=r.get('risk')
                dist=r.get('distance')
                safety=round((dist or 0)+float(p.get('risk',.5))*(risk or 0),4) if dist is not None else None
                composite=round((r.get('eta_minutes') or 0)+4*float(p.get('risk',.5))*(risk or 0),4) if dist is not None else None
                rows.append({'algorithm':{'greedy':'GBFS','bidirectional':'Bi-BFS','weighted':'Weighted A*','astar':'A*'}.get(alg,alg.upper()),
                    'traffic':label,'traffic_value':traffic,'expanded':r['expanded'],
                    'distance':dist,'travel_time':r['eta_minutes'],
                    'composite':composite,'safety':safety,'risk':risk,
                    'runtime':r['runtime_ms'],'found':dist is not None})
        return jsonify({'rows':rows,'basis':{'requested_nodes':count,'sample_nodes':len(allowed),
              'start':nodes[anchor],'goal':nodes[goal], 'pair_count':1,
              'objective':objective,'source':g['source']+'; simulated traffic and risk',
              'description':'Connected directed BFS sample from selected start. All 10 algorithms × three synthetic traffic levels; depth-limited searches can return N/A, and runtimes are single measurements.'}})
    except Exception as ex:
        return jsonify({'error':str(ex)}),400

from api.dispatch import run_scenario
@app.post('/api/emergency-dispatch')
def emergency_dispatch():
    try:
        p=request.get_json(force=True) or {}
        opts={k:p[k] for k in ('count','ambulances','rescue_vans','fire_engines','seed','traffic','deadline','blocked_zones','algorithm') if k in p}
        return jsonify(run_scenario(**opts))
    except (ValueError,TypeError,KeyError) as ex:
        return jsonify({'error':str(ex)}),400

@app.post('/api/dispatch-compare')
def dispatch_compare():
    try:
        p=request.get_json(force=True) or {}
        opts={k:p[k] for k in ('count','ambulances','rescue_vans','fire_engines','seed','traffic','deadline','blocked_zones') if k in p}
        rows=[]
        for strategy in ('backtracking','backjumping','forward_checking','local_search','greedy'):
            o=run_scenario(**opts,algorithm=strategy)['stats']
            rows.append({'strategy':strategy,'assigned':o['allocated'],'unassigned':o['unallocated'],'mean_response_min':o['mean_response_min'],'runtime_ms':o['solver_runtime_ms'],'constraint_checks':o['constraint_checks'],'expanded_nodes':o['expanded_nodes'],'generated_nodes':o['generated_nodes'],'lookahead_checks':o['lookahead_checks']})
            rows[-1].update({k:o[k] for k in ('expanded_nodes','generated_nodes','lookahead_checks','backtracks','backjumps','domain_pruned','local_iterations','budget_hits')})
        return jsonify({'rows':rows,'note':'Bounded CSP search and local improvement; no global optimality guarantee; synthetic scenarios.'})
    except (ValueError,TypeError,KeyError) as ex:return jsonify({'error':str(ex)}),400
