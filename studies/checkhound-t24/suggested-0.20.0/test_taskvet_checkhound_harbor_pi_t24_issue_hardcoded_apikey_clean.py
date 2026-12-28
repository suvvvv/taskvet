# Tests that taskvet 0.20.0 suggests, made from /tests/test_outputs.py: put this file in the same folder.
# Each one passed with the reference solution and failed with the wrong solutions named above it,
# which pass the task's own tests. Check them against the instructions before you keep them.

import sys
sys.path.insert(0, '/app')
from src.apikey import verify_api_key


# catches: apikey.py:8 'bearer ' -> '' (taskvet [12194437])
def test_bearer_with_k_live_1():
    assert verify_api_key('k_live_1', {'k_live_1'}) is True
