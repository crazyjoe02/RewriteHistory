import json, csv, sys
gn = int(sys.argv[1]); P = '/home/claude/bbsite/data/1887/'
games = json.load(open(P + 'games.json'))
rows = list(csv.DictReader(open(P + 'schedule.csv', newline=''))); fn = list(rows[0].keys())
for g in games:
    if g['game_num'] != gn: continue
    a, h = g['away'], g['home']
    r = next((r for r in rows if r['GameNum'] == str(gn) and r['HomeAbbr'] == h and r['AwayAbbr'] == a), None)
    if r is None:
        r = {k: '' for k in fn}; r.update(Season='1887', GameNum=str(gn), Date=g['date'], HomeAbbr=h, AwayAbbr=a); rows.append(r)
    r['AwayScore'] = str(g['linescore']['rows'][0]['R']); r['HomeScore'] = str(g['linescore']['rows'][1]['R'])
    r['BoxScoreSlug'] = f"{gn}-{a}-{h}".lower()
    print(gn, a, r['AwayScore'], h, r['HomeScore'])
rows.sort(key=lambda r: (int(r['GameNum']), r['HomeAbbr']))
w = csv.DictWriter(open(P + 'schedule.csv', 'w', newline=''), fieldnames=fn, lineterminator='\r\n'); w.writeheader(); w.writerows(rows)
