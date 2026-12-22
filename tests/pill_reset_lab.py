"""Lab check: the pill's own free-reset path, called once against a real test account.

Run inside the signed-in lab container, where the pill is installed at
/home/lab/bin/quota-pill. It makes exactly one reset request through the pill's
code (the same call its "Reset for free" button makes) and prints only the
worker's outcome word and the pill's line for it: never a token or identifier.
Use it on an account that has no free reset: the expected answer is `noCredit`.
On an account with a free reset this really uses one up.

    docker exec -u lab -e HOME=/home/lab chatgpt-lab-router-c \\
        python3 -I - < tests/pill_reset_lab.py
"""
import importlib.machinery
import importlib.util
import sys
import uuid

PILL = '/home/lab/bin/quota-pill'
loader = importlib.machinery.SourceFileLoader('quota_pill_probe', PILL)
spec = importlib.util.spec_from_loader('quota_pill_probe', loader)
pill = importlib.util.module_from_spec(spec)
loader.exec_module(pill)

name = 'one'
home = pill.codex_home_for(name)
reply = None
if pill.ask_worker is not None and home is not None:
    try:
        reply = pill.ask_worker(home, 'account/rateLimitResetCredit/consume',
                                {'creditId': None, 'idempotencyKey': str(uuid.uuid4())})
    except Exception:  # the pill shows one line for a worker that cannot be asked
        reply = None
outcome = reply.get('result', {}).get('outcome') if isinstance(reply, dict) else None
print('outcome:', outcome)
print('line:', pill.OUTCOME_TEXT.get(outcome) or pill.COULD_NOT_START)
