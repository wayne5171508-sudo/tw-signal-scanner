"""用法(在 research/raw,行情抓完後): python3 ../fetch_trust.py 2015-01-01 2021-12-31。投信買賣超,只抓 trust11 需要的訊號日。"""
import json,os,re,sys,time,glob,gzip,urllib.request
a,b=sys.argv[1:3]; out=json.load(open("trust.json")) if os.path.exists("trust.json") else {}
days=[os.path.basename(f)[:10] for f in sorted(glob.glob("twse/*.json.gz")) if json.load(gzip.open(f))["t"]]
seg=[d for d in days if a<=d<=b]; need=[days[days.index(r)-1] for r in seg[::11]]
def g(u):
    for i in range(6):
        try: return json.loads(urllib.request.urlopen(urllib.request.Request(u,headers={"User-Agent":"Mozilla/5.0"}),timeout=40).read())
        except Exception as e: print(repr(e)[:80],flush=True); time.sleep(20*(i+1))
    sys.exit("放棄 "+u)
for d in need:
    if d in out: continue
    r={}; j=g(f"https://www.twse.com.tw/rwd/zh/fund/T86?date={d.replace('-','')}&selectType=ALLBUT0999&response=json")
    k=g(f"https://www.tpex.org.tw/www/zh-tw/insti/dailyTrade?type=Daily&sect=EW&date={d.replace('-','/')}&response=json"); t=next(x for x in k["tables"] if x.get("data"))
    for F,D,nm in((j["fields"],j["data"],"投信買賣超股數"),(t["fields"],t["data"],None)):
        F=[re.sub(r"\s","",x) for x in F]; i=F.index(nm) if nm else next(n for n,x in enumerate(F) if x.startswith("投信") and ("淨買" in x or "買賣超" in x))
        r.update({str(x[0]).strip():float(str(x[i]).replace(",","")) for x in D if re.fullmatch(r"[1-9]\d{3}",str(x[0]).strip())})
    out[d]=r; print(d,len(r),flush=True); json.dump(out,open("trust.json.tmp","w")); os.rename("trust.json.tmp","trust.json"); time.sleep(2.2)
print("done",len(out))
