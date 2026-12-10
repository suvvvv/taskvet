#!/bin/bash
cp /tests/shop_test.go /app/shop_test.go
cd /app
if go test ./... 2>&1; then
  echo 1 > /logs/verifier/reward.txt
else
  echo 0 > /logs/verifier/reward.txt
fi
