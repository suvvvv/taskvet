#!/bin/bash
# Every step uses this. Harbor copies tests/ to /tests, then the step's own tests/ over it.
cd /app
if python -m pytest -q /tests --continue-on-collection-errors --ctrf /logs/verifier/ctrf.json; then
  echo 1 > /logs/verifier/reward.txt
else
  echo 0 > /logs/verifier/reward.txt
fi
