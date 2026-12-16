#!/usr/bin/python3
import sys

sys.path.insert(0, '/opt/lab-slurm/bin')
from lab_recovery import run_once

if __name__ == '__main__':
    run_once()
