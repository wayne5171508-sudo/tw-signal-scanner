"""用法: python3 study.py dev|val|final [只跑這些規則]。final 只准帶 dev+val 都過的規則。"""
import gzip,json,glob,os,sys,re,datetime as D
import numpy as np,pandas as pd
COST=.23; K=3
SEG={"dev":("2018-01-01","2021-12-31"),"val":("2022-01-01","2024-12-31"),"final":("2025-01-01","2026-12-31")}
def num(x):
    try: return float(str(x).replace(",","").strip())
    except ValueError: return np.nan
def parse(m,f):
    t=json.load(gzip.open(f))["t"]
    if not t: return []
    F=[re.sub(r"<.*?>|\s","",x) for x in t["fields"]]; ix=lambda *n: next(i for i,x in enumerate(F) if x in n)
    c_,o_,h_,l_,cl_,v_=ix("證券代號","代號"),ix("開盤價","開盤"),ix("最高價","最高"),ix("最低價","最低"),ix("收盤價","收盤"),ix("成交金額","成交金額(元)")
    out=[]
    for r in t["data"]:
        c=str(r[c_]).strip()
        if not re.fullmatch(r"[1-9]\d{3}",c) or re.match(r"28|58|60(05|12|15|16|20|21|23|24|26)",c): continue
        if m=="twse":
            s=re.sub(r"<.*?>","",r[ix("漲跌(+/-)")]).strip(); d=num(r[ix("漲跌價差")]); d=np.nan if s.upper()=="X" else (-d if s=="-" else d)
        else: d=num(r[ix("漲跌")])
        out.append((c,num(r[o_]),num(r[h_]),num(r[l_]),num(r[cl_]),d,num(r[v_])))
    return out
def load(a,b):
    rows=[]
    for m in("twse","tpex"):
        for f in sorted(glob.glob(m+"/*.json.gz")):
            d=os.path.basename(f)[:10]
            if a<=d<=b: rows+=[(d,)+r for r in parse(m,f)]
    df=pd.DataFrame(rows,columns="d code o h l c chg val".split()).drop_duplicates(["d","code"])
    return {k:df.pivot(index="d",columns="code",values=k) for k in("o","h","l","c","chg","val")}
def tick(p): return np.select([p<10,p<50,p<100,p<500,p<1000],[.01,.05,.1,.5,1.],5.)
def lim(ref,up):
    x=ref*(1.1 if up else .9); t=tick(x); return np.round((np.floor(x/t+1e-6) if up else np.ceil(x/t-1e-6))*t,2)
def roc(s): y,m,d=re.findall(r"\d+",s); return f"{int(y)+1911}-{int(m):02d}-{int(d):02d}"
def main(seg,only=None):
    a,b=SEG[seg]; warm=str(D.date.fromisoformat(a)-D.timedelta(130)); W=load(warm,b)
    o,h,l,c,chg,val=(W[k] for k in("o","h","l","c","chg","val")); days=o.index
    ref=c-chg; r=(c/ref-1).where(ref.notna(),c/o-1); intr=c/o-1
    dis=pd.DataFrame(False,index=days,columns=o.columns)
    for _,code,per in json.load(open("punish.json")):
        z=re.findall(r"\d{2,3}/\d{1,2}/\d{1,2}",per)
        if code in dis.columns and len(z)==2: dis.loc[roc(z[0]):roc(z[1]),code]=True
    upL=pd.DataFrame(lim(ref.values,True),days,o.columns); dnL=pd.DataFrame(lim(ref.values,False),days,o.columns)
    lu=(c>=upL-1e-6)&ref.notna(); ld=(c<=dnL+1e-6)&ref.notna()
    av=val.rolling(20,min_periods=20).mean().shift(1); pc=c.shift(1)
    lr=np.log1p(r); roll=lambda n: lr.rolling(n,min_periods=n).sum().shift(1)
    ok=(av>=1e8)&(pc>=10)&(pc<=100)&ref.notna()&o.notna()&~dis&(o<upL-1e-6)&(o>dnL+1e-6)
    gap=o/ref-1; pr=r.shift(1); tug=np.log1p(intr).rolling(20,min_periods=20).sum().shift(1); mx=r.rolling(20,min_periods=20).max().shift(1)
    R5,R60=roll(5),roll(60); hot=(val/val.rolling(20,min_periods=20).mean().shift(1)).shift(1)
    S={"gapup_s":(-1,gap.where(gap>=.03)),"gapdn_l":(1,(-gap).where(gap<=-.03)),"lu_s":(-1,av.where(lu.shift(1,fill_value=False))),"ld_l":(1,av.where(ld.shift(1,fill_value=False))),
       "volup_s":(-1,pr.where((pr>=.05)&(hot>=2))),"rev5_s":(-1,R5),"rev5_l":(1,-R5),"tug_s":(-1,-tug),"tug_l":(1,tug),"lott_s":(-1,mx),"mom60_l":(1,R60)}
    no=o.shift(-1); res=[]; T=pd.DataFrame(tick(o.values),days,o.columns)
    seld=(days>=a)
    for k,(sg,sc) in S.items():
        if only and k not in only: continue
        e=o+sg*T; ct=pd.DataFrame(tick(c.values),days,o.columns)
        x=c-sg*ct; stuck=lu if sg<0 else ld; x=x.where(~stuck,no*(1-sg*.01)-sg*ct)
        st=e*(1-sg*.03); hit=(h>=st) if sg<0 else (l<=st); xs=(st-sg*T).where(hit,x)
        rk=sc.where(ok).rank(axis=1,ascending=False,method="first")<=K
        for nm,px in(("hold",x),("sl3",xs)):
            net=((px/e-1)*100*sg-COST).where(rk); gross=((c/o-1)*100*sg).where(rk); dm=net.mean(axis=1)[seld].dropna()
            y=dm.groupby(dm.index.str[:4]).mean().round(2).to_dict(); n=len(dm); t=dm.mean()/dm.std()*n**.5 if n>2 else np.nan
            top=dm.sort_values()[:-5].mean() if n>10 else np.nan
            res.append((k,nm,n,int(net[seld].count().sum()),gross[seld].stack().mean(),dm.mean(),t,(net[seld].stack()>0).mean()*100,top,y))
            if seg=="final" or only: net[seld].stack().reset_index().to_json(f"trades_{seg}_{k}_{nm}.json",orient="values")
    print(seg,"交易日",int(seld.sum()),"每日可選",round(ok[seld].sum(axis=1).mean()),"處置格數",int(dis[seld].sum().sum()))
    print(f"{'rule':9}{'exit':5}{'days':>5}{'n':>6}{'毛%':>7}{'淨%':>7}{'t':>7}{'勝率':>6}{'去5日':>7}  年")
    for x in res: print(f"{x[0]:9}{x[1]:5}{x[2]:5}{x[3]:6}{x[4]:7.2f}{x[5]:7.2f}{x[6]:7.2f}{x[7]:6.0f}{x[8]:7.2f}  {x[9]}")
    json.dump([list(x) for x in res],open(f"res_{seg}.json","w"),ensure_ascii=False)
if __name__=="__main__": main(sys.argv[1],sys.argv[2:] or None)
