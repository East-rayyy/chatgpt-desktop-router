#!/usr/bin/env python3
"""Stand-in for the app's worker in the launcher tests. It never talks to OpenAI.

CHATGPT_ROUTER_TEST_WORKER selects the behavior:
  ok             answer the allowance request with a recorded reply
  request-first  send a worker-side request that reuses the reply id, then answer
  signed-out     answer with the recorded not-signed-in error
  other-error    answer with a different error code
  two-windows    answer with two allowance windows, the shorter one used up, and two free resets
  credit         answer with one available free reset, and also answer a reset-credit
                 consume: the outcome comes from CHATGPT_ROUTER_TEST_CONSUME_OUTCOME
                 (default "reset"; "stall" never answers), and the parameters it
                 received are written to the file named by
                 CHATGPT_ROUTER_TEST_CONSUME_PARAMS
  stall          never answer
"""
import json
import os
import sys
import time
from pathlib import Path

mode = os.environ.get('CHATGPT_ROUTER_TEST_WORKER', 'ok')
if mode == 'stall':
    time.sleep(60)
replies = {
    'ok': {'id': 1, 'result': {'ordinaryUsageAllowed': True, 'rateLimits': {
        'limitId': 'codex', 'primary': {'usedPercent': 40, 'windowDurationMins': 10080, 'resetsAt': 1797896216},
        'secondary': None, 'planType': 'pro'}, 'rateLimitResetCredits': {'availableCount': 0, 'credits': []}}},
    'signed-out': {'id': 1, 'error': {'code': -32600,
                                      'message': 'codex account authentication required to read rate limits'}},
    'other-error': {'id': 1, 'error': {'code': -32000, 'message': 'something else went wrong'}},
    'two-windows': {'id': 1, 'result': {'ordinaryUsageAllowed': False, 'rateLimits': {
        'limitId': 'codex', 'primary': {'usedPercent': 40, 'windowDurationMins': 10080, 'resetsAt': 1797896216},
        'secondary': {'usedPercent': 100, 'windowDurationMins': 300, 'resetsAt': 1797600000}, 'planType': 'pro',
        'rateLimitReachedType': 'secondary'}, 'rateLimitResetCredits': {'availableCount': 2, 'credits': []}}},
    'credit': {'id': 1, 'result': {'ordinaryUsageAllowed': True, 'rateLimits': {
        'limitId': 'codex', 'primary': {'usedPercent': 40, 'windowDurationMins': 10080, 'resetsAt': 1797896216},
        'secondary': None, 'planType': 'pro'}, 'rateLimitResetCredits': {'availableCount': 1, 'credits': [
        {'id': 'credit-one', 'grantedAt': 1797000000, 'expiresAt': 1799500000, 'status': 'unused',
         'resetType': 'weekly', 'title': 'One free reset', 'description': 'Made up for the check.'}]}}},
}
for line in sys.stdin:
    try:
        message = json.loads(line)
    except ValueError:
        continue
    if mode == 'credit' and message.get('id') == 1 \
            and message.get('method') == 'account/rateLimitResetCredit/consume':
        where = os.environ.get('CHATGPT_ROUTER_TEST_CONSUME_PARAMS')
        if where:
            try:
                Path(where).write_text(json.dumps(message.get('params') or {}) + '\n')
            except OSError:
                pass
        outcome = os.environ.get('CHATGPT_ROUTER_TEST_CONSUME_OUTCOME', 'reset')
        if outcome != 'stall':
            sys.stdout.write(json.dumps({'id': 1, 'result': {'outcome': outcome}}) + '\n')
            sys.stdout.flush()
        continue
    if message.get('id') == 1 and message.get('method') == 'account/rateLimits/read':
        if mode == 'request-first':
            sys.stdout.write(json.dumps({'id': 1, 'method': 'client/someRequest', 'params': {}}) + '\n')
        if mode != 'stall':
            sys.stdout.write(json.dumps(replies.get(mode, replies['ok'])) + '\n')
        sys.stdout.flush()
