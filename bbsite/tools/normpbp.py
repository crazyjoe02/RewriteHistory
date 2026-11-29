import sys, glob, re
FIX = {'1887 Cleveland Blues': 'Cleveland Blues', 'Saint Louis Browns': 'St. Louis Browns', 'LOUISVILLE COLONELS': 'Louisville Colonels'}
for f in glob.glob(f'/tmp/g1887box{sys.argv[1]}/*.md'):
    out = []
    for l in open(f).read().splitlines():
        l = l.strip()
        if not l: continue
        for k, v in FIX.items(): l = l.replace(k, v)
        if l.startswith('- '): l = '- ' + l[2:].strip().strip('"')
        out.append(l)
    open(f, 'w').write('\n'.join(out) + '\n')
    print(f, sum(1 for l in out if l.startswith('###')), 'halves')
