"""Deterministic educational emergency dispatch CSP, NOT a real dispatch system."""
import math, random, time

KINDS=('medical','fire','accident','flood')
SKILLS={'medical':('ambulance',),'fire':('fire_engine',),'accident':('ambulance','rescue_van'),'flood':('rescue_van','fire_engine')}
PRIORITIES={'medical':4,'fire':4,'accident':3,'flood':2}
SPEED={'ambulance':26.,'fire_engine':22.,'rescue_van':23.}

def km(a,b):
    r=6371.;p1,p2=math.radians(a[0]),math.radians(b[0]);dlat=p2-p1;dlon=math.radians(b[1]-a[1]);return 2*r*math.asin(min(1,math.sqrt(math.sin(dlat/2)**2+math.cos(p1)*math.cos(p2)*math.sin(dlon/2)**2)))

def build_cases(count=100, ambulances=10, rescue_vans=5, fire_engines=15, seed=24, center=(23.8069,90.3687), traffic=.45, deadline=120, blocked_zones=0, algorithm='backtracking'):
    count=int(count)
    if count not in (100,150,250):raise ValueError('Request count must be 100, 150 or 250')
    quantities=(int(ambulances),int(rescue_vans),int(fire_engines))
    if any(n<0 or n>50 for n in quantities) or sum(quantities)<1:raise ValueError('Unit counts must be between 0 and 50, with at least one unit')
    if not 0<=float(traffic)<=1 or not 10<=float(deadline)<=240:raise ValueError('Invalid traffic or deadline')
    if not 0<=int(blocked_zones)<=20:raise ValueError('Invalid blocked zones')
    if algorithm not in ('backtracking','backjumping','forward_checking','local_search','greedy'):raise ValueError('Unsupported CSP solver')
    rng=random.Random(int(seed));units=[];requests=[];lat,lon=center
    for type_name,n in zip(('ambulance','rescue_van','fire_engine'),quantities):
        for i in range(n):
            units.append({'id':f'{type_name[:2].upper()}-{i+1:02d}','type':type_name,'location':[lat+rng.uniform(-.025,.025),lon+rng.uniform(-.028,.028)],'capacity':rng.choice([4,5,6,7,8]),'ready_min':rng.randrange(0,20,5)})
    blocked=[{'id':f'B{i+1}','location':[lat+rng.uniform(-.025,.025),lon+rng.uniform(-.028,.028)],'radius_km':.18} for i in range(int(blocked_zones))]
    for i in range(count):
        category=KINDS[i%4] if i<4 else rng.choices(KINDS,[.38,.25,.24,.13])[0]
        location=[lat+rng.uniform(-.025,.025),lon+rng.uniform(-.028,.028)]
        requests.append({'id':f'INC-{i+1:03d}','type':category,'location':location,'severity':rng.randint(1,5),'reported_min':rng.randint(0,80),'demand':rng.choice([1,1,1,2]),'deadline_min':float(deadline)})
    return units,requests,blocked

from functools import lru_cache
from time import perf_counter
import random


def solve(units, requests, blocked, traffic=.45, deadline=120, algorithm='backtracking'):
    start = perf_counter()
    counters = dict(expanded_nodes=0, generated_nodes=0, constraint_checks=0,
                    lookahead_checks=0, backtracks=0, backjumps=0,
                    domain_pruned=0, local_iterations=0, budget_hits=0)
    U = {u['id']: u for u in units}
    R = {r['id']: r for r in requests}
    initial = {uid: (u['capacity'], float(u['ready_min']), tuple(u['location']))
               for uid,u in U.items()}
    skills = {rid: tuple(uid for uid,u in U.items() if u['type'] in SKILLS[r['type']])
              for rid,r in R.items()}
    @lru_cache(maxsize=200000)
    def trip(kind, pos, rid):
        loc = R[rid]['location']; direct = km(pos,loc)
        penalty = sum(.22 for b in blocked if km(b['location'],loc)<b['radius_km'] or km(b['location'],pos)<b['radius_km'])
        return 60*(1.38*direct+penalty)/(SPEED[kind]*max(.25,1-.52*float(traffic))), direct
    def domain(rid, state, allowed=None):
        r=R[rid]; out=[]
        for uid in skills[rid]:
            if allowed is not None and uid not in allowed: continue
            counters['constraint_checks']+=1
            cap,ready,pos=state[uid]
            if cap<r['demand']: continue
            travel,d=trip(U[uid]['type'],pos,rid)
            arr=max(r['reported_min'],ready)+travel
            if arr>r['reported_min']+r['deadline_min']: continue
            score=arr+.25*travel+(.7 if U[uid]['type']=='fire_engine' and r['type']=='flood' else 0)
            out.append((score,uid,arr,travel,d))
        return sorted(out,key=lambda o:(o[0],o[1]))
    def tie(rid):
        r=R[rid]; return (-r['severity'],-r['demand'],r['reported_min'],rid)
    def mrv(ids,state,allowed=None):
        ds={rid:domain(rid,state,None if allowed is None else allowed[rid]) for rid in ids}
        rid=min(ids,key=lambda x:(len(ds[x]),*tie(x)))
        return rid,ds[rid]
    def place(state,rid,o):
        _,uid,arr,travel,d=o; r=R[rid]
        old=state[uid]
        state[uid]=(old[0]-r['demand'],arr+8+3*r['severity'],tuple(r['location']))
        row=dict(request=rid,incident=r['type'],severity=r['severity'],unit=uid,
                 unit_type=U[uid]['type'],arrival_min=round(arr,2),response_min=round(arr-r['reported_min'],2),
                 travel_min=round(travel,2),distance_proxy_km=round(d,3),location=r['location'])
        return old,row
    def objective(rows):
        return len(rows),-sum(r['response_min'] for r in rows)
    def greedy(ids,state,preferred=None):
        # Fixed sequence; optionally prefer one vehicle for a local-search neighbor.
        rows=[]
        for rid in ids:
            counters['expanded_nodes']+=1
            opts=domain(rid,state); counters['generated_nodes']+=len(opts)
            if not opts: continue
            o=next((o for o in opts if preferred and o[1]==preferred.get(rid)),opts[0])
            _,row=place(state,rid,o); rows.append(row)
        return rows
    def window_search(ids,base,mode):
        # All-or-nothing bounded subproblem. Fixed order for conflict-directed BJ.
        state=base.copy(); path=[]; best=[]; best_state=base.copy(); used=0
        order=sorted(ids,key=lambda r:(len(domain(r,base)),*tie(r)))
        allowed={r:set(skills[r]) for r in ids}
        budget=180
        def dfs(todo, domains):
            nonlocal used,best,best_state
            if objective([p[2] for p in path])>objective(best):
                best=[p[2] for p in path]; best_state=state.copy()
            if not todo: return True,set()
            if used>=budget: return False,None
            used+=1; counters['expanded_nodes']+=1
            if mode=='backjumping':
                rid=todo[0]; opts=domain(rid,state)
            else:
                rid,opts=mrv(todo,state,domains if mode=='forward_checking' else None)
            rest=[r for r in todo if r!=rid]
            counters['generated_nodes']+=len(opts)
            # All earlier assignments on compatible vehicles are conservative dependencies.
            conflict={p[0] for p in path if p[1] in skills[rid]}
            for o in opts:
                if used>=budget: return False,None
                uid=o[1]; old,row=place(state,rid,o); path.append((rid,uid,row))
                next_domains=domains; wipe=False
                if mode=='forward_checking':
                    next_domains={r:set(domains[r]) for r in rest}
                    # Capacity only shrinks. Arrival feasibility is recomputed, since
                    # a later relocation can improve distance; do not permanently prune it.
                    for r in rest:
                        counters['lookahead_checks']+=1
                        if uid in next_domains[r] and state[uid][0]<R[r]['demand']:
                            next_domains[r].remove(uid); counters['domain_pruned']+=1
                        if not next_domains[r]: wipe=True
                if wipe:
                    ok,why=False,set()
                else:
                    ok,why=dfs(rest,next_domains)
                if ok: return True,set()
                path.pop(); state[uid]=old; counters['backtracks']+=1
                if why is None: return False,None
                if mode=='backjumping':
                    if rid not in why:
                        counters['backjumps']+=1
                        return False,why
                    conflict.update(why-{rid})
            return False,conflict
        ok,why=dfs(order,allowed)
        if ok: return [p[2] for p in path],state
        if why is None: counters['budget_hits']+=1
        # Compare feasible partial search result plus greedy completion against baseline.
        remaining=[r for r in order if r not in {a['request'] for a in best}]
        a=best+greedy(remaining,best_state)
        gs=base.copy(); b=greedy(order,gs)
        return (a,best_state) if objective(a)>objective(b) else (b,gs)
    # Window selection is dynamic MRV on the current feasible domain.
    state=initial.copy(); pending=list(R); rows=[]; sequence=[]
    if algorithm in ('backtracking','backjumping','forward_checking'):
        while pending:
            order=sorted(pending,key=lambda r:(len(domain(r,state)),*tie(r)))
            window=order[:6]; pending=[r for r in pending if r not in window]
            batch,state=window_search(window,state,algorithm); rows.extend(batch)
    elif algorithm in ('local_search','greedy'):
        while pending:
            order=sorted(pending,key=lambda r:(len(domain(r,state)),*tie(r)))
            batch=order[:6]; pending=[r for r in pending if r not in batch]
            sequence.extend(batch); rows.extend(greedy(batch,state))
        if algorithm=='local_search':
            rng=random.Random(24); current=sequence[:]; preferred={r['request']:r['unit'] for r in rows}
            for iteration in range(60 if current else 0):
                counters['local_iterations']+=1
                neighbor=current[:]; p=preferred.copy()
                if iteration%2==0 and len(neighbor)>1:
                    x,y=rng.sample(range(len(neighbor)),2); neighbor[x],neighbor[y]=neighbor[y],neighbor[x]
                else:
                    rid=rng.choice(neighbor)
                    if not skills[rid]: continue
                    p[rid]=rng.choice(skills[rid])
                trial=greedy(neighbor,initial.copy(),p)
                if objective(trial)>objective(rows):
                    rows=trial; current=neighbor; preferred={r['request']:r['unit'] for r in rows}
    else: raise ValueError('Unsupported CSP solver')
    done={a['request'] for a in rows}
    unassigned=[dict(id=r['id'],type=r['type'],reason='No assignment found within bounded search and scheduling constraints') for r in requests if r['id'] not in done]
    stats=dict(requests=len(requests),allocated=len(rows),unallocated=len(unassigned),units=len(units),
               within_deadline=sum(a['response_min']<=R[a['request']]['deadline_min'] for a in rows),
               mean_response_min=round(sum(a['response_min'] for a in rows)/len(rows),2) if rows else None,
               solver_runtime_ms=round((perf_counter()-start)*1000,2),strategy=algorithm,**counters)
    return dict(assignments=rows,unassigned=unassigned,stats=stats,warning='Educational bounded scheduling CSP; geodesic travel proxies, not verified road routes. No global optimality guarantee.')



def run_scenario(**options):
    args={k:options[k] for k in ('count','ambulances','rescue_vans','fire_engines','seed','traffic','deadline','blocked_zones','algorithm') if k in options}
    units,reqs,blocks=build_cases(**args)
    solution=solve(units,reqs,blocks,traffic=args.get('traffic',.45),deadline=args.get('deadline',120),algorithm=args.get('algorithm','backtracking'))
    solution.update({'units':units,'blocked_zones':blocks,'requests_preview':reqs[:30],'parameters':args})
    return solution
