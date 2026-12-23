import urllib.request,json,time,sys
def g(u): return json.loads(urllib.request.urlopen(urllib.request.Request(u,headers={"User-Agent":"Mozilla/5.0"}),timeout=40).read())
out=[]; a0,a1,fn=(int(sys.argv[1]),int(sys.argv[2]),sys.argv[3]) if len(sys.argv)>3 else (2017,2026,"punish.json")
for y in range(a0,a1+1):
    for a,b in (("01-01","06-30"),("07-01","12-31")):
        s,e=f"{y}-{a}",f"{y}-{b}"
        for m,u in (("twse",f"https://www.twse.com.tw/rwd/zh/announcement/punish?startDate={s.replace('-','')}&endDate={e.replace('-','')}&response=json"),
                  ("tpex",f"https://www.tpex.org.tw/www/zh-tw/bulletin/disposal?startDate={s.replace('-','/')}&endDate={e.replace('-','/')}&response=json")):
            try:
                j=g(u); rows=j["data"] if m=="twse" else j["tables"][0]["data"]; i=6 if m=="twse" else 5
                out+=[[m,str(r[2]).strip(),r[i]] for r in rows]; print(m,s,len(rows),flush=True)
            except Exception as x: print(m,s,repr(x)[:100],flush=True)
            time.sleep(4 if m=="twse" else 1)
json.dump(out,open(fn,"w"),ensure_ascii=False); print("done",len(out))
