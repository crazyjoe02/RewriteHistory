"""Decode compact Chrome-encoded WIS boxes into raw2spec format. usage: dec.py in.txt out.txt"""
import sys, re
PH=[" enters the game to pitch."," enters the game as a pinch-hitter for "," enters the game as a pinch-runner for "," enters the game at "," to rest the starter."," as a defensive replacement."," grounds it thru the hole to "," for a single."," grounds out to the pitcher."," grounds out to "," hits a shallow flyout to "," flies out to deep "," flies out to "," lines out to "," pops out to "," hits an infield single to "," lines a single to "," hits a groundball single to "," grounds a single to "," steals second base."," steals 2B."," is caught stealing 2B."," is caught trying to steal 2B."," is nailed stealing 2B."," draws the walk."," takes ball four."," walks."," strikes out swinging."," strikes out on a ball out of the zone."," swings and misses for strike 3."," hits a triple."," scores."," grounds into a "," double play."," hits into a "," fielder's choice."," can't handle a groundball and "," boots a routine grounder and "," misplays a routine grounder and "," reaches on the error."," lays down a sacrifice bunt to "," All runners advance."," They get the force at 2B, but the batter beats the throw to 1B to avoid the DP."," grounds to 2B."," grounds to SS."," smokes a line drive single to "," hits a line drive single to "," bloops a single to "," hits a bloop single to "," hits a flyball double to "," hits a line drive double to "," is issued the free pass."," is intentionally walked."," lines a solo homer to "," hits a Texas League single to "," can't handle the pitch and is charged with a passed ball."," fouls out to "," hits a sacrifice bunt to "," swipes 2B."," steals third base."," steals 3B."," hits a flyball single to "," is caught stealing 3B."," takes strike 3 looking."," is frozen on strike 3."," takes a pitch off the "," is hit in the "," by a pitch."," throws a wild pitch and all runners advance."," lets one get away and all runners advance on the wild pitch."," can't handle a flyball and "," misplays a lazy flyball and "," reaches on a 2-base error."," hits a shallow flyout down the LF line."," is safe at 3B in a close play."," grounds one back to the pitcher who throws to second for the force."," smacks a 2-run homer to "," rips a liner to "," skies one to "," that falls in for a double."," hits a laser beam into "," fields the groundball but makes a bad throw to 1B."," reaches on the throwing error."]
AL='ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789'+"!$*+<>^_{}[]()|,.-'@\""
assert len(PH)==83==len(AL)
NAMES=["Cincinnati Red Stockings","LOUISVILLE COLONELS","1887 Cleveland Blues","Saint Louis Browns","Chicago White Stockings","Pittsburgh Alleghenys","New York Giants","Philadelphia Quakers","Boston Beaneaters","Baltimore Orioles","Brooklyn Grays","Philadelphia Athletics"]
def team(prefix):
    m=[n for n in tnames if n.startswith(prefix.strip())]; assert len(m)==1,(prefix,m); return m[0]
src=open(sys.argv[1]).read().split('\n'); out=[]
full=[]
def D(s):
    r=[];i=0
    while i<len(s):
        c=s[i]
        if c=='~': n=full[AL.index(s[i+1])]; r.append(n[0]+'.'+n[n.index(' ')+1:]); i+=2
        elif c=='`': r.append(PH[AL.index(s[i+1])]); i+=2
        else: r.append(c); i+=1
    return ''.join(r)
pog=None; tnames=[]; mode=None
def flush():
    if pog: out.append('POG '+pog)
for L in src:
    if not L: continue
    if L.startswith('@'):
        flush()
        gid,park,ls,pog=L[1:].split('|')
        out+= ['@@@ GID '+gid,'PARK '+park,'LS 0 1 2 3 4 5 6 7 8 9 x R H E '+ls]
        idx=sorted((ls.find(n if n!="Cincinnati Red Stockings" else "Cincinnati Red Stocking"),n) for n in NAMES if (n if n!="Cincinnati Red Stockings" else "Cincinnati Red Stocking") in ls)
        tnames=[n for _,n in idx]; assert len(tnames)==2, ls
        mode=None
        continue
    if L.startswith('N') and mode!='tab' and '|' in L and not L.startswith('N.'):
        full=L[1:].split('|'); mode='pbp'; continue
    if L.startswith('#') and mode=='pbp':
        m=re.match(r'#(\d+) (.*)$',L); out.append(f'### Inning {m.group(1)} - {team(m.group(2))}'); continue
    if L.startswith('=T'):
        mode='tab'; out += [tnames[int(L[2])],'Basic View Advanced View Fielding','Player Pos % AB R H RBI BB SO LOB AVG']; pit=False; continue
    if mode=='pbp': out.append(D(L)); continue
    # tables
    if ': ' in L: out.append(D(L)); continue
    m=re.match(r'^P(.)(?:\[(.*?)\])? (\d+\.\d) (\d+) (\d+) (\d+) (\d+) (\d+) (\d+) (\S+)$',L)
    if m:
        if not pit: out.append('Player % IP H R ER BB SO HR PC ERA'); pit=True
        n=full[AL.index(m.group(1))]; dec=(', '+m.group(2)) if m.group(2) else ''
        out.append(f"{n}{dec} 100 {' '.join(m.group(i) for i in range(3,10))} 0 {m.group(10)}"); continue
    m=re.match(r'^(.)([A-Z0-9-]+) (\d+ \d+ \d+ \d+ \d+ \d+)$',L)
    assert m, L
    out.append(f"{full[AL.index(m.group(1))]} {m.group(2)} 100 {m.group(3)} 0 .000")
flush()
open(sys.argv[2],'w').write('\n'.join(out)+'\n')
