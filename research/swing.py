"""用法(在 research/raw 執行): python3 ../swing.py dev|val|final [規則...];規則見 SWING.md。"""
import glob,gzip,json,os,re,sys,datetime as D
import numpy as np,pandas as pd
sys.path.insert(0,os.path.dirname(os.path.abspath(__file__)))
import study
SEG={"dev":("2015-01-01","2021-12-31"),"val":("2022-01-01","2024-12-31"),"final":("2025-01-01","2026-12-31")}
FEE,TAX,K=.000399,.003,10
FIN=re.compile(r"28|58|60(05|12|15|16|20|21|23|24|26)")
def bench0050(a,b):
    """0050 每日收盤與參考價。"""
    out={}
    for f in sorted(glob.glob("twse/*.json.gz")):
        d=os.path.basename(f)[:10]
        if not a<=d<=b: continue
        t=json.load(gzip.open(f))["t"]
        for r in (t or {}).get("data",[]):
            if r[0].strip()=="0050":
                c,x=study.num(r[8]),study.num(r[10]); s=re.sub(r"<.*?>","",r[9]).strip()
                out[d]=(c,np.nan if s.upper()=="X" else c-(-x if s=="-" else x))
    return pd.DataFrame(out,index=["c","ref"]).T
def fill_ref(c,o,chg,ex):
    """官方參考價;沒有漲跌價差又不是除權息日(減資等)用開盤,回傳格數。"""
    ref=c-chg
    e=ex.reindex(index=c.index,columns=c.columns); ref=e.where(e.notna()&c.notna(),ref)
    odd=ref.isna()&c.notna()
    return ref.where(~odd,o),int(odd.sum().sum())
def rebal_days(days):
    out=[]
    for ym in sorted({d[:7] for d in days}):
        x=[d for d in days if d[:7]==ym and d>=ym+"-10"]
        if len(x)>1: out.append(x[1])
    return out
def rank_signals(P,rev,R,i):
    """換股日 R(第 i 天)的各規則分數,只用到 i-1。"""
    c,ret,lr=P["c"],P["ret"],P["lr"]; w=lr.iloc[i-120:i]; full=w.notna().sum()>=110
    idx=np.exp(w.fillna(0).cumsum()); last=idx.iloc[-1]
    s={"mom":(lr.iloc[i-120:i-20].sum()).where(full),
       "hi120":(last/idx.max()+1e-6*(last-1)).where(full),
       "lowvol":(-ret.iloc[i-60:i].std()).where(ret.iloc[i-60:i].notna().sum()>=55)}
    y,m=int(R[:4]),int(R[5:7]); L=lambda k:(lambda z:f"{(z-1)//12}-{(z-1)%12+1:02d}")(y*12+m-1-k)
    g=lambda k: pd.Series(rev.get(L(k),{}),dtype=float).reindex(c.columns)
    M=pd.concat([g(k) for k in range(15)],axis=1); one=M[0]/M[12].where(M[12]>0)-1
    b=M[[12,13,14]].sum(axis=1,min_count=3); s["rev_yoy"]=(M[[0,1,2]].sum(axis=1,min_count=3)/b.where(b>0)-1).where(one>0)
    h=M[list(range(12))]; s["rev_high"]=one.where((M[0]>=h.max(axis=1))&(h.notna().sum(axis=1)==12))
    dd=pd.concat([g(k)-g(k+12) for k in range(12)],axis=1); sd=dd.std(axis=1); s["sue_rev"]=(dd[0]/sd.where(sd>0)).where(dd.notna().sum(axis=1)==12)
    v=ret.iloc[i-60:i]; up=np.expm1(lr.iloc[i-60:i].sum()); s["volmom"]=(up/v.std()).where((v.notna().sum()>=55)&(up>0))
    return s,M[0].notna()&M[12].notna()
def run(P,rev,dis,a,b,picker,cost=True,k=K,reb=None):
    """回傳 每期 Series(以換股日為索引)、每期名單、換手率。每檔期間報酬 = 開盤進到下次換股開盤,續抱不收成本。"""
    o,c,ref,av=P["o"],P["c"],P["ref"],P["av"]; days=list(c.index); reb=reb or [d for d in rebal_days(days) if a<=d<=b]
    out,names,prev,turn={},{},set(),[]
    pick={R:picker(R,days.index(R)) for R in reb[:-1]}
    for j,R in enumerate(reb[:-1]):
        i,i2=days.index(R),days.index(reb[j+1]); cur=pick[R]; nxt=set(pick.get(reb[j+1],[])); r=[]
        for x in cur:
            C,O,F=c[x].values,o[x].values,ref[x].values; e=O[i]; g=C[i]/e
            for t in range(i+1,i2):
                if not np.isnan(C[t]): g*=C[t]/F[t]
            t=i2
            while t<min(i2+10,len(days)) and (np.isnan(O[t]) or O[t]<=P["dn"][x].values[t]+1e-6):
                if not np.isnan(C[t]): g*=C[t]/F[t]
                t+=1
            if t<len(days) and not np.isnan(O[t]): g*=O[t]/F[t]; px=O[t]
            else: g*=.9; px=C[~np.isnan(C)][-1]
            if cost:
                if x not in prev: g*=(1-FEE)/(1+study.tick(np.array([e]))[0]/e)
                if x not in nxt: g*=(1-FEE-TAX)*(1-study.tick(np.array([px]))[0]/px)
            r.append(g-1)
        turn.append(len(set(cur)-prev)/max(1,len(cur))); prev=set(cur); out[R]=np.mean(r) if r else 0.; names[R]=cur
    return pd.Series(out),names,float(np.mean(turn[1:]))
def ann(x,per=12): return ((1+x).prod()**(per/len(x))-1)*100
def tval(x): return x.mean()/x.std()*len(x)**.5
def lim(ref,up):
    """漲跌停價;2015-06-01 以前是 7%。"""
    p=np.where(ref.index<"2015-06-01",.07,.10)[:,None]; x=ref.values*(1+p if up else 1-p); t=study.tick(x)
    return pd.DataFrame(np.round((np.floor(x/t+1e-6) if up else np.ceil(x/t-1e-6))*t,2),ref.index,ref.columns)
def prep(W,ex,dis):
    o,c,chg,val=W["o"],W["c"],W["chg"],W["val"]; ref,odd=fill_ref(c,o,chg,ex); ret=c/ref-1
    return {"o":o,"c":c,"ref":ref,"ret":ret,"lr":np.log1p(ret.clip(lower=-.99)),"av":val.fillna(0).rolling(20,min_periods=20).mean().shift(1),"pc":c.ffill(limit=5).shift(1),
            "up":lim(ref,True),"dn":lim(ref,False),"dis":dis,"odd":odd}
def allowed(P,i): return (P["av"].iloc[i]>=1e8)&(P["pc"].iloc[i]>=10)&~P["dis"].iloc[i]&P["o"].iloc[i].notna()&(P["o"].iloc[i]<P["up"].iloc[i]-1e-6)
def bench(b50,reb):
    if b50 is None: return None
    idx=(b50.c/b50.ref).cumprod(); op=lambda R: idx.index.get_loc(R)-1     # 用換股日前一天收盤近似
    return pd.Series({R:idx.iloc[op(reb[j+1])]/idx.iloc[op(R)]-1 for j,R in enumerate(reb[:-1])})
def row(n,net,gross,pool,b5,names,tn,per=12):
    ex=net-pool; eq=(1+net).cumprod(); yr=(ex.groupby(ex.index.str[:4]).mean()*100).round(2)
    return dict(rule=n,periods=len(net),net_ann=round(ann(net,per),1),gross_ann=round(ann(gross,per),1),pool_ann=round(ann(pool,per),1),
        b50_ann=None if b5 is None else round(ann(b5,per),1),ex_m=round(ex.mean()*100,2),t=round(tval(ex),2),mdd=round((eq/eq.cummax().clip(lower=1)-1).min()*100),turn=round(tn*100),avg_n=round(np.mean([len(x) for x in names.values()]),1),years=yr.to_dict())
def trust11(P,trust,a,b,b50):
    c=P["c"]; days=list(c.index); reb=[d for d in days if a<=d<=b][::11]
    def pk(R,i):
        x=pd.Series(trust[days[i-1]],dtype=float).reindex(c.columns)*c.iloc[i-1]; return list(x.where(allowed(P,i)&(x>0)).dropna().sort_values(ascending=False,kind="stable").index[:5])
    (net,names,tn),gross=run(P,None,None,a,b,pk,reb=reb),run(P,None,None,a,b,pk,cost=False,reb=reb)[0]
    pool=run(P,None,None,a,b,lambda R,i:list(c.columns[allowed(P,i)]),cost=False,reb=reb)[0]
    return row("trust11",net,gross,pool,bench(b50,reb),names,tn,252/11)
def suite(P,rev,a,b,only=None,b50=None):
    c=P["c"]; days=list(c.index); reb=[d for d in rebal_days(days) if a<=d<=b]; S,ok,hasrev={}, {}, {}
    for R in reb:
        i=days.index(R); S[R],hasrev[R]=rank_signals(P,rev,R,i)
        ok[R]=allowed(P,i)
        S[R]["combo"]=-(S[R]["rev_yoy"].where(ok[R]).rank(ascending=False)+S[R]["mom"].where(ok[R]).rank(ascending=False))
    pool={v:run(P,rev,None,a,b,lambda R,i:list(c.columns[ok[R]&(hasrev[R] if v else True)]),cost=False)[0] for v in(False,True)}
    b5=bench(b50,reb)
    RV=("rev_yoy","rev_high","combo","sue_rev")
    res=[]
    for n in("rev_yoy","rev_high","mom","hi120","lowvol","combo","sue_rev","volmom"):
        if only and n not in only: continue
        pk=lambda R,i: list(S[R][n].where(ok[R]).dropna().sort_values(ascending=False,kind="stable").index[:K])
        net,names,tn=run(P,rev,None,a,b,pk); gross=run(P,rev,None,a,b,pk,cost=False)[0]
        res.append(row(n,net,gross,pool[n in RV],b5,names,tn))
    rng=np.random.default_rng(1); rd=[]
    for _ in range(200 if not only else 0):
        x=run(P,rev,None,a,b,lambda R,i:list(rng.choice(c.columns[ok[R]],K,replace=False)),cost=False)[0]-pool[False]; rd.append(x.mean()*100)
    return res,rd,pool[False],b5,round(np.mean([v.sum() for v in ok.values()]))
def main(seg,only):
    a,b=SEG[seg]; warm=str(D.date.fromisoformat(a)-D.timedelta(260)); W=study.load(warm,b); idx,cols=W["c"].index,W["c"].columns
    e=pd.DataFrame(json.load(open("exref.json")),columns=["d","code","ref"]).drop_duplicates(["d","code"]).pivot(index="d",columns="code",values="ref")
    dis=pd.DataFrame(False,index=idx,columns=cols)
    for fn in("punish_old.json","punish.json"):
        for _,code,per in json.load(open(fn)):
            z=re.findall(r"\d{2,3}/\d{1,2}/\d{1,2}",per)
            if code in cols and len(z)==2: dis.loc[study.roc(z[0]):study.roc(z[1]),code]=True
    b50=bench0050(warm,b); x=e["0050"].reindex(b50.index); b50["ref"]=x.where(x.notna(),b50.ref)
    P=prep(W,e,dis); res,rd,pool,b5,n=suite(P,json.load(open("rev.json")),a,b,only,b50)
    if not only or "trust11" in only: res.append(trust11(P,json.load(open("trust.json")),a,b,b50))
    print(seg,"交易日",len(idx),"池平均",n,"減資等不比價格數",P["odd"],"0050 缺參考價",int(b50.ref.isna().sum()))
    print("全池等權年化 %.1f  0050 含息年化 %.1f  相關 %.2f"%(ann(pool),ann(b5),pool.corr(b5)))
    if rd: print("隨機 200 次 每期超額平均 %.3f%% 標準差 %.3f"%(np.mean(rd),np.std(rd)))
    for r in res: print(json.dumps(r,ensure_ascii=False))
    json.dump(res,open(f"swing_{seg}.json","w"),ensure_ascii=False)
if __name__=="__main__": main(sys.argv[1],sys.argv[2:] or None)
