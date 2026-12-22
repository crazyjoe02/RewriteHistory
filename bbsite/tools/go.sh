#!/bin/bash
# usage: tools/go.sh N   (expects /tmp/enc{N}.txt)
set -e
N=$1; cd /home/claude/bbsite
D=$(awk -F, -v n=$N '$2==n{print $3;exit}' data/1887/schedule.csv)
mkdir -p /tmp/raw$N /tmp/g1887box$N; rm -f /tmp/raw$N/*
python3 tools/dec.py /tmp/enc$N.txt /tmp/raw$N/a.txt
python3 tools/raw2spec.py $N $D | sed 's/IBB.*//'
python3 tools/normpbp.py $N >/dev/null
awk -F, -v n=$N '$2==n{print "  sched:",$5"@"$4}' data/1887/schedule.csv | tr '\n' ' '; echo
cd tools && python3 -c "
import gb87, specs1887_g$N as s
for sp in s.SPECS: gb87.build(sp, write=False)
" 2>&1 | grep -v "^  BAT" 
