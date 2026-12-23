"""獨立核對 swing.py(不共用程式碼,純迴圈)。在 research/raw 執行: python3 ../check_swing.py month|trust(可同時跑);比對 swing_dev.json。"""
import gzip,json,glob,os,re,sys,math,statistics as st
A,B="2015-01-01","2021-12-31"
def n(x):
    try: return float(str(x).replace(",",""))
    except ValueError: return None
def tk(p):
    for a,t in((10,.01),(50,.05),(100,.1),(500,.5),(1000,1)):
        if p<a: return t
    return 5
def bound(ref,up,d):
    q=.07 if d<"2015-06-01" else .1; x=ref*(1+q if up else 1-q); t=tk(x)
    return round((math.floor(x/t+1e-6) if up else math.ceil(x/t-1e-6))*t,2)
ex={}
for d,c,r in json.load(open("exref.json")): ex.setdefault((d,c),r)
bad=re.compile("28|58|60(05|12|15|16|20|21|23|24|26)"); px={}; days=[]; e50=[]
for f in sorted(glob.glob("twse/*.gz")):
    d=os.path.basename(f)[:10]
    if d<"2014-04-01": continue
    t=json.load(gzip.open(f))["t"]
    if not t: continue
    days.append(d); D=px[d]={}
    for r in t["data"]:
        s=r[0].strip(); o,c,v,x=n(r[5]),n(r[8]),n(r[4]),n(r[10]); g=re.sub("<[^>]*>","",r[9]).strip()
        ref=None if c is None or x is None or g.upper()=="X" else c+x if g=="-" else c-x
        if s=="0050": e50.append((d,c,ex.get((d,s)) or ref))
        if len(s)==4 and s.isdigit() and s[0]!="0" and not bad.match(s): D[s]=[o,c,ref,v]
    for r in json.load(gzip.open("tpex/"+d+".json.gz"))["t"]["data"]:
        s=r[0].strip(); c,x,o,v=n(r[2]),n(r[3]),n(r[4]),n(r[9])
        if len(s)==4 and s.isdigit() and s[0]!="0" and not bad.match(s) and s not in D: D[s]=[o,c,None if c is None or x is None else c-x,v]
    for s,q in D.items():
        if q[1] is not None:
            if ex.get((d,s)) is not None: q[2]=ex[d,s]
            if q[2] is None: q[2]=q[0]
        else: q[2]=None
pun={}
for fn in("punish_old.json","punish.json"):
    for _,c,p in json.load(open(fn)):
        z=re.findall(r"(\d{2,3})/(\d{1,2})/(\d{1,2})",p)
        if len(z)==2: pun.setdefault(c,[]).append(tuple("%d-%02d-%02d"%(int(y)+1911,int(m),int(q)) for y,m,q in z))
rev=json.load(open("rev.json")); trust=json.load(open("trust.json"))
def q(i,s): return px[days[i]].get(s,[None]*4)
def ok(i,s):
    o=q(i,s)[0]; ref=q(i,s)[2]
    if o is None or ref is None or o>=bound(ref,1,days[i])-1e-6: return False
    if sum(q(j,s)[3] or 0 for j in range(i-20,i))/20<1e8: return False
    pc=next((q(j,s)[1] for j in range(i-1,i-6,-1) if q(j,s)[1] is not None),None)
    return pc is not None and pc>=10 and not any(a<=days[i]<=b for a,b in pun.get(s,[]))
def rets(i,s,a,b): return [q(j,s)[1]/q(j,s)[2]-1 if q(j,s)[1] and q(j,s)[2] else None for j in range(i-a,i-b)]
def mon(d,k): y,m=int(d[:4]),int(d[5:7]); z=y*12+m-1-1-k; return "%d-%02d"%(z//12,z%12+1)
def rv(d,s,k): return rev.get(mon(d,k),{}).get(s)
def has(d,s): return rv(d,s,0) is not None and rv(d,s,12) is not None
def yoy(d,s): return rv(d,s,0)/rv(d,s,12)-1 if has(d,s) and rv(d,s,12)>0 else None
def f_mom(i,s):
    r=rets(i,s,120,0)
    return None if sum(x is not None for x in r)<110 else sum(math.log1p(x) for x in r[:100] if x is not None)
def f_hi(i,s):
    r=rets(i,s,120,0)
    if sum(x is not None for x in r)<110: return
    e=1; m=0
    for x in r: e*=1+(x or 0); m=max(m,e)
    return e/m+1e-6*(e-1)
def f_low(i,s):
    r=[x for x in rets(i,s,60,0) if x is not None]; return -st.stdev(r) if len(r)>=55 else None
def f_vm(i,s):
    r=[x for x in rets(i,s,60,0) if x is not None]; u=math.prod(1+x for x in r)-1
    return u/st.stdev(r) if len(r)>=55 and u>0 else None
def f_y3(i,s):
    d=days[i]; a=[rv(d,s,k) for k in(0,1,2)]; b=[rv(d,s,k) for k in(12,13,14)]; y=yoy(d,s)
    return sum(a)/sum(b)-1 if None not in a+b and sum(b)>0 and y is not None and y>0 else None
def f_rh(i,s):
    a=[rv(days[i],s,k) for k in range(12)]; return yoy(days[i],s) if None not in a and a[0]>=max(a) else None
def f_sue(i,s):
    d=days[i]; a=[(rv(d,s,k),rv(d,s,k+12)) for k in range(12)]
    if any(None in x for x in a): return
    z=[x-y for x,y in a]; v=st.stdev(z); return z[0]/v if v>0 else None
def f_tr(i,s):
    x=trust[days[i-1]].get(s); c=q(i-1,s)[1]; return x*c if x and c and x>0 else None
def hold(i,i2,s,cost,new,out):
    e=q(i,s)[0]; g=q(i,s)[1]/e if q(i,s)[1] else 1; t=i+1
    while t<len(days):
        o,c,ref,_=q(t,s)
        if t>=i2 and (t>=i2+10 or (o is not None and o>bound(ref,0,days[t])+1e-6)): break
        if c is not None: g*=c/ref
        t+=1
    o,ref=(q(t,s)[0],q(t,s)[2]) if t<len(days) else (None,None)
    if o is not None: g*=o/ref; p=o
    else: g*=.9; p=next(q(j,s)[1] for j in range(len(days)-1,-1,-1) if q(j,s)[1] is not None)
    if cost and new: g*=(1-.000399)/(1+tk(e)/e)
    if cost and out: g*=(1-.000399-.003)*(1-tk(p)/p)
    return g-1
def period(reb,picks,cost): 
    r=[]
    for j in range(len(reb)-1):
        pv=picks[j-1] if j else []; nx=picks[j+1] if j+1<len(reb)-1 else []
        x=[hold(reb[j],reb[j+1],s,cost,s not in pv,s not in nx) for s in picks[j]]; r.append(sum(x)/len(x) if x else 0)
    return r
seg=[i for i,d in enumerate(days) if A<=d<=B]; mr=[]
for ym in sorted({days[i][:7] for i in seg}):
    x=[i for i in seg if days[i][:7]==ym and int(days[i][8:])>=10]
    if len(x)>1: mr.append(x[1])
def go(reb,fs,k,per,revpool=()):
    U=[sorted(s for s in px[days[i]] if ok(i,s)) for i in reb[:-1]]
    PA=period(reb,U,0); PR=period(reb,[[s for s in u if has(days[i],s)] for i,u in zip(reb,U)],0) if revpool else None; out={}
    ann=lambda r: round((math.prod(1+x for x in r)**(per/len(r))-1)*100,1)
    for nm,f in fs.items():
        P=[]
        for i,u in zip(reb,U):
            if nm=="combo":
                a={s:v for s in u if (v:=f_y3(i,s)) is not None}; b={s:v for s in u if (v:=f_mom(i,s)) is not None}
                rk=lambda D,s:(sum(v>D[s] for v in D.values())*2+sum(v==D[s] for v in D.values())+1)/2
                z={s:-(rk(a,s)+rk(b,s)) for s in a if s in b}
            else: z={s:v for s in u if (v:=f(i,s)) is not None}
            P.append(sorted(z,key=lambda s:(-z[s],s))[:k])
        N=period(reb,P,1); e=[a-b for a,b in zip(N,PR if nm in revpool else PA)]
        out[nm]=dict(net_ann=ann(N),ex_m=round(st.mean(e)*100,2),t=round(st.mean(e)/st.stdev(e)*len(e)**.5,2),picks=len(N))
    cum=[1]
    for _,c,r in e50: cum.append(cum[-1]*c/r)
    b=[cum[reb[j+1]]/cum[reb[j]]-1 for j in range(len(reb)-1)]
    return out,ann(PA),ann(b)
if sys.argv[1]=="month": R,pa,b5=go(mr,{"rev_yoy":f_y3,"rev_high":f_rh,"mom":f_mom,"hi120":f_hi,"lowvol":f_low,"combo":None,"sue_rev":f_sue,"volmom":f_vm},10,12,("rev_yoy","rev_high","combo","sue_rev"))
else: R,pa,b5=go(seg[::11],{"trust11":f_tr},5,252/11)
print("全池年化",pa,"0050 年化",b5)
M={r["rule"]:r for r in json.load(open("swing_dev.json"))}
for k,v in R.items(): print(k,v,"主程式",{x:M[k][x] for x in("net_ann","ex_m","t","periods")},"一致" if all(abs(v[x]-M[k][x])<=.11 for x in("net_ann","ex_m","t")) else "不一致")
