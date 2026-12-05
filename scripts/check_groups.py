"""Re-check market grouping from price data: `.venv/bin/python scripts/check_groups.py`.

Prints three measures per house pair (commodities with >=50 hourly snapshots and median >=5 listings):
hourly log-return correlation (useless: ~0 everywhere), cross-item log-price dispersion (lower = more alike),
and 6-hour-block median return correlation (the discriminating one). See docs/API_NOTES.md.
"""
import math, itertools, collections, statistics as st
from wow_ah.config import load_config
from wow_ah import analysis as an
con = an.connect(load_config())
H = [110,111,113,114,116,117,119,120,121,123,124,125]
rows = con.execute("""
  SELECT st.house_id, st.item_id, CAST(round(st.ts/3600.0) AS BIGINT) h, st.p10, st.n_auctions
  FROM item_stats st JOIN snapshots sn USING (snapshot_id)
  WHERE sn.kind='commodities' AND st.p10 IS NOT NULL AND st.house_id IN (110,111,113,114,116,117,119,120,121,123,124,125)""").fetchall()
series = collections.defaultdict(dict); depth = collections.defaultdict(list)
for hid, iid, h, p, n in rows:
    series[(hid,iid)][h] = p; depth[(hid,iid)].append(n)
liquid = {k for k,v in depth.items() if len(v) >= 50 and st.median(v) >= 5}
def logret(k):
    s = series[k]; ks = sorted(s); return {b: math.log(s[b]/s[a]) for a,b in zip(ks, ks[1:]) if b-a == 1}
R = {k: logret(k) for k in liquid}
byhouse = collections.defaultdict(set)
for h,i in liquid: byhouse[h].add(i)
def pair_stats(ha, hb):
    zs=[]; lvl=[]
    for i in byhouse[ha] & byhouse[hb]:
        ra, rb = R[(ha,i)], R[(hb,i)]
        common = [t for t in ra if t in rb]
        if len(common) < 30: continue
        x = [ra[t] for t in common]; y = [rb[t] for t in common]
        if st.pstdev(x) == 0 or st.pstdev(y) == 0: continue
        c = max(min(st.correlation(x,y), 0.999), -0.999); zs.append(math.atanh(c))
        sa, sb = series[(ha,i)], series[(hb,i)]
        lvl.append(st.median([abs(math.log(sa[t]/sb[t])) for t in sa if t in sb]))
    if len(zs) < 10: return None
    return round(math.tanh(st.mean(zs)),3), round(st.median(lvl),3), len(zs)
res = {}
for a,b in itertools.combinations(H,2):
    r = pair_stats(a,b)
    if r: res[(a,b)] = r
print("top pairs by mean hourly-return correlation (corr, median level gap, n_items)")
for (a,b),v in sorted(res.items(), key=lambda x:-x[1][0])[:20]: print(" ", a, b, v)
print("\nBlackwater vs A/H houses")
for bw in (116,117,121,125):
    print(" ", bw, {h: res.get(tuple(sorted((bw,h)))) for h in (110,113,111,114,119,120,123,124)})
print("\nA/H pairing")
for a in (110,111,119,123):
    print(" ", a, {h: res.get(tuple(sorted((a,h)))) for h in (113,114,120,124)})

# --- cross-sectional: correlation across items of each item's median log price (relative price structure)
med = {k: math.log(st.median(series[k].values())) for k in liquid}
def xsec(ha, hb):
    items = sorted(byhouse[ha] & byhouse[hb])
    if len(items) < 30: return None
    x = [med[(ha,i)] for i in items]; y = [med[(hb,i)] for i in items]
    # residual dispersion: std of log ratio after removing the mean offset (lower = more alike)
    d = [a-b for a,b in zip(x,y)]
    return round(st.pstdev(d),3), len(items)
# --- 6h block medians, returns between consecutive blocks
def blocks(k):
    s = series[k]; b = collections.defaultdict(list)
    for t,p in s.items(): b[t//6].append(p)
    bm = {kk: math.log(st.median(v)) for kk,v in b.items() if len(v) >= 3}
    ks = sorted(bm); return {b2: bm[b2]-bm[b1] for b1,b2 in zip(ks,ks[1:]) if b2-b1 == 1}
B = {k: blocks(k) for k in liquid}
def blockcorr(ha, hb):
    zs=[]
    for i in byhouse[ha] & byhouse[hb]:
        ra, rb = B[(ha,i)], B[(hb,i)]; common = [t for t in ra if t in rb]
        if len(common) < 8: continue
        x=[ra[t] for t in common]; y=[rb[t] for t in common]
        if st.pstdev(x)==0 or st.pstdev(y)==0: continue
        zs.append(math.atanh(max(min(st.correlation(x,y),0.999),-0.999)))
    return (round(math.tanh(st.mean(zs)),3), len(zs)) if len(zs) >= 10 else None
print("\n=== cross-item log-price dispersion (lower = more alike) | 6h-block return corr (higher = co-move)")
for bw in (116,117,121,125):
    print(" BW", bw)
    for h in (110,113,111,114,119,120,123,124):
        print("    vs", h, xsec(bw,h), blockcorr(bw,h))
print(" A/H")
for a in (110,111,119,123):
    for h in (113,114,120,124):
        print("   ", a, h, xsec(a,h), blockcorr(a,h))
