import urllib.request,json,gzip,os,sys,time,datetime as D
m=sys.argv[1]; os.makedirs(m,exist_ok=True)
def g(u):
    r=urllib.request.Request(u,headers={"User-Agent":"Mozilla/5.0"})
    return json.loads(urllib.request.urlopen(r,timeout=40).read())
d,end=(D.date.fromisoformat(x) for x in (sys.argv[2:4] or ['2018-01-01','2026-12-22'])); bad=0
while d<=end:
    f=f"{m}/{d}.json.gz"
    if d.weekday()<5 and not os.path.exists(f):
        u=(f"https://www.twse.com.tw/rwd/zh/afterTrading/MI_INDEX?date={d:%Y%m%d}&type=ALLBUT0999&response=json" if m=="twse" else
           f"https://www.tpex.org.tw/www/zh-tw/afterTrading/dailyQuotes?date={d:%Y/%m/%d}&type=EW&response=json")
        try:
            j=g(u); t=[x for x in j.get("tables",[]) if len(x.get("data") or [])>300]
            if t and m=="tpex" and str(j.get("date"))!=f"{d:%Y%m%d}": print("date mismatch",d,j.get("date"),flush=True); t=[]
            with gzip.open(f+".tmp","wt") as h: json.dump({"stat":j.get("stat"),"t":({"fields":t[0]["fields"],"data":t[0]["data"]} if t else None)},h,ensure_ascii=False)
            os.rename(f+".tmp",f); bad=0
        except Exception as e:
            bad+=1; print(d,repr(e)[:120],flush=True); time.sleep(min(300,30*bad))
            if bad>12: sys.exit("too many errors")
            continue
        time.sleep(2.2)
    d+=D.timedelta(1)
print("done")
