"""Convert compact WIS box text (@@@ GID blocks) into /tmp/g1887boxN/*.md PBP files and tools/specs1887_gN.py."""
import sys, re, glob
gnum, date = int(sys.argv[1]), sys.argv[2]
LABELS = {"Boston Beaneaters":"BSN","Philadelphia Quakers":"PHI","Cleveland Blues":"CLV","Chicago White Stockings":"CHC",
 "Pittsburgh Alleghenys":"PIT","New York Giants":"NYG","Louisville Colonels":"LOU","Philadelphia Athletics":"PAT",
 "Cincinnati Red Stockings":"CIN","Baltimore Orioles":"BLN","Brooklyn Grays":"BRO","St. Louis Browns":"STL"}
def norm(t):
    t = t.replace("1887 Cleveland Blues","Cleveland Blues").replace("Saint Louis Browns","St. Louis Browns").replace("LOUISVILLE COLONELS","Louisville Colonels")
    return "Cincinnati Red Stockings" if t.startswith("Cincinnati Red Stocking") else t
text = "".join(open(f).read() for f in sorted(glob.glob(f"/tmp/raw{gnum}/*.txt")))
BAT = re.compile(r"^(.+?) ([A-Z0-9]{1,2}(?:-[A-Z0-9]{1,2})*) \d+ (\d+) (\d+) (\d+) (\d+) (\d+) (\d+) \d+ \S+$")
PIT = re.compile(r"^(.+?)(?:, (.+?))? \d+ (\d+\.\d) (\d+) (\d+) (\d+) (\d+) (\d+) (\d+) \d+ (\S+)$")
specs = []
for blk in text.split("@@@ GID ")[1:]:
    L = blk.strip("\n").split("\n"); gid = int(L[0]); park = L[1][5:]
    ls = L[2]
    names = [n for n in ["1887 Cleveland Blues","Saint Louis Browns","LOUISVILLE COLONELS","Cincinnati Red Stocking"]+list(LABELS) if n in ls]
    pos = sorted((ls.index(n), n) for n in names if not (n=="Cleveland Blues" and "1887 Cleveland Blues" in ls) and not (n=="Cincinnati Red Stockings" and "Cincinnati Red Stocking " in ls and "Cincinnati Red Stockings" not in ls))
    pos = [p for i,p in enumerate(pos) if not any(p[0]>q[0] and p[0]<q[0]+len(q[1]) for q in pos)]
    (ia, an), (ih, hn) = pos[0], pos[1]
    atoks = ls[ia+len(an):ih].split(); htoks = ls[ih+len(hn):].split()
    alabel, hlabel = norm(an), norm(hn)
    ni = len(atoks)-3
    line = {'a':[int(x) for x in atoks[:ni]], 'h':[None if x=='x' else int(x) for x in htoks[:ni]]}
    rhe = {'a':[int(x) for x in atoks[ni:ni+3]], 'h':[int(x) for x in htoks[ni:ni+3]]}
    # PBP
    k = 3; pbp = []; half_team = None; ibb = {'a':[], 'h':[]}
    while L[k].startswith("### ") or not (norm(L[k]) in (alabel, hlabel) and L[k+1].startswith("Basic View")):
        s = L[k]; pbp.append(s if s.startswith("###") else "- "+s)
        if s.startswith("###"): half_team = 'a' if norm(s.split(" - ",1)[1])==alabel else 'h'
        m = re.match(r"^(\S+) is intentionally walked", s)
        if m: ibb[half_team].append(m.group(1))
        k += 1
    open(f"/tmp/g1887box{gnum}/{gid}.md","w").write("\n".join(pbp)+"\n")
    # WIS line score shows only the last 10 innings; rebuild early innings from PBP
    nin = max(int(re.match(r"### Inning (\d+)", x).group(1)) for x in pbp if x.startswith("###"))
    if nin > len(line['a']):
        runs = {}; cur = None
        for x in pbp:
            if x.startswith("###"):
                m2 = re.match(r"### Inning (\d+) - (.*)", x); cur = (int(m2.group(1)), 'a' if norm(m2.group(2))==alabel else 'h'); runs[cur] = 0; continue
            n = x.count(' scores')
            if re.search(r'homer|homerun|grand slam', x):
                mm = re.search(r'(\d)-run', x); n += int(mm.group(1)) if mm else (4 if 'grand slam' in x else 1)
            runs[cur] += n
        k = nin - len(line['a'])
        for t in 'ah': line[t] = [runs.get((i, t), 0) for i in range(1, k+1)] + line[t]
        print("  prepended innings 1 -", k, "from PBP")
    # tables
    side = {}; cur = None; mode = None
    for s in L[k:]:
        if norm(s) in (alabel, hlabel) and s not in ("Batting",):
            cur = 'a' if norm(s)==alabel else 'h'; side[cur] = {'bat':[], 'pit':[], 'fn':{}}; mode='bat'; continue
        if cur is None: continue
        if s.startswith("Player %"): mode='pit'; continue
        if s.startswith(("Basic View","Player Pos","Game Totals","Batting","Baserunning","Fielding","POG ")): continue
        if mode=='bat' and (m := BAT.match(s)):
            side[cur]['bat'].append(f"{m.group(1)}|{m.group(2)}|{' '.join(m.group(i) for i in range(3,9))}"); continue
        if mode=='pit' and (m := PIT.match(s)):
            side[cur]['pit'].append(f"{m.group(1)}|{m.group(2) or ''}|{' '.join(m.group(i) for i in range(3,11))}"); continue
        if ": " in s:
            key, val = s.split(": ",1); side[cur]['fn']["E" if key=="Errors" else key] = val; continue
        print("UNPARSED", gid, s)
    for t in 'ah':
        if ibb[t]:
            fn = side[t]['fn']; items = list(fn.items()); new = {}
            for kk, v in items:
                if kk in ("SB","CS","E","PB") and "IBB" not in new: new["IBB"] = ", ".join(ibb[t])
                new[kk] = v
            new.setdefault("IBB", ", ".join(ibb[t])); side[t]['fn'] = new
    pogl = [s for s in L if s.startswith("POG ")][0][4:]
    best = None
    for t in 'ah':
        for r in side[t]['bat'] + side[t]['pit']:
            n = r.split('|')[0]
            if pogl.startswith(n+" ") and (best is None or len(n) > len(best[0])): best = (n, t)
    pog = {"player": best[0], "team": LABELS[alabel if best[1]=='a' else hlabel], "note": pogl[len(best[0])+1:]}
    specs.append(dict(season=1887, gnum=gnum, date=date, gid=gid, away=LABELS[alabel], home=LABELS[hlabel], alabel=alabel, hlabel=hlabel,
        loc=park, pog=pog, line=line, rhe=rhe, abat=side['a']['bat'], hbat=side['h']['bat'], apit=side['a']['pit'], hpit=side['h']['pit'],
        afn=side['a']['fn'], hfn=side['h']['fn']))
    print(gid, alabel, "@", hlabel, rhe, "IBB", ibb)
with open(f"tools/specs1887_g{gnum}.py","w") as f:
    f.write(f'D = "{date}"\nSPECS = [\n' + ",\n".join(repr(s) for s in specs) + "\n]\n")
