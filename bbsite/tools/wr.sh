#!/bin/bash
set -e
cd /home/claude/bbsite/tools
for N in "$@"; do
python3 -c "
import gb87, specs1887_g$N as s
for sp in s.SPECS: gb87.build(sp, write=True)
" 2>&1 | tail -1
cd ..; python3 tools/sched.py $N | tail -1; cd tools
done
