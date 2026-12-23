"""用法(在 research/raw 執行): python3 ../fetch_extra.py ex|rev 2014 2021。ex=除權息參考價,rev=月營收。"""
import urllib.request,json,re,sys,time,os
k,a,b=sys.argv[1],int(sys.argv[2]),int(sys.argv[3])
def g(u):
    for i in range(6):
        try: return urllib.request.urlopen(urllib.request.Request(u,headers={"User-Agent":"Mozilla/5.0"}),timeout=60).read()
        except Exception as e:
            if getattr(e,"code",0)==404: return b""
            print(u[-40:],repr(e)[:80],flush=True); time.sleep(20*(i+1))
    sys.exit("放棄 "+u)
if k=="ex":
    out=[]
    for y in range(a,b+1):
        for q in range(4):
            s,e=f"{q*3+1:02d}01",("0331","0630","0930","1231")[q]
            j=json.loads(g(f"https://www.twse.com.tw/rwd/zh/exRight/TWT49U?startDate={y}{s}&endDate={y}{e}&response=json")); r=j.get("data") or []
            for x in r:
                z=re.findall(r"\d+",x[0]); out.append([f"{int(z[0])+1911}-{z[1]}-{z[2]}",x[1].strip(),float(x[4].replace(",",""))])
            j=json.loads(g(f"https://www.tpex.org.tw/www/zh-tw/bulletin/exDailyQ?startDate={y}/{s[:2]}/{s[2:]}&endDate={y}/{e[:2]}/{e[2:]}&response=json")); r2=j["tables"][0]["data"]
            for x in r2:
                z=re.findall(r"\d+",x[0]); out.append([f"{int(z[0])+1911}-{z[1]}-{z[2]}",x[1].strip(),float(x[4].replace(",",""))])
            print(y,q+1,len(r),len(r2),flush=True); time.sleep(3)
    json.dump(out,open("exref.json","w")); print("done",len(out))
else:
    out={}
    for y in range(a,b+1):
        for m in range(1,13):
            d={}
            for mk in("sii","otc"):
                for t in(0,1):
                    s=g(f"https://mopsov.twse.com.tw/nas/t21/{mk}/t21sc03_{y-1911}_{m}_{t}.html").decode("big5","ignore")
                    for c,v in re.findall(r"<td align=center>(\d{4})</td>\s*<td align=left>.*?</td>\s*<td[^>]*>.*?([-\d,]+)\s*</td>",s,re.S): d[c]=float(v.replace(",",""))
                    time.sleep(.8)
            out[f"{y}-{m:02d}"]=d; print(y,m,len(d),flush=True)
    json.dump(out,open("rev.json","w")); print("done")
