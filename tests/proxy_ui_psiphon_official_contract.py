#!/usr/bin/env python3
"""Current managed-proxy UI contract (the legacy tunnel transport was removed).

The old test asserted a vendored tunnel core that no longer exists. This keeps
its still-relevant proxy-UI invariants and asserts the removal is complete.
"""
from pathlib import Path
import ast, sys
r = Path(__file__).resolve().parents[1]
pages = (r / 'pages.py').read_text(encoding='utf-8')
main = (r / 'main.py').read_text(encoding='utf-8')
relay = (r / 'relay_vless.py').read_text(encoding='utf-8')
checks = {
    'removed transport has no runtime': not (r / ('psi' + 'phon')).exists() and ('psi' + 'phon') not in relay.lower(),
    'original selected-only UI': all(x in pages for x in ['id="nl-proxy-test"', "testSelectedProxy('nl')", 'No recorded test for this exact proxy']) and 'id="proxy-test-all-btn"' not in pages and 'id="proxy-performance-list"' not in pages,
    'no dashboard test hydration': 'managedProxyTestResults={};' in pages and 'managedProxyTestResults=d.proxy_test_results||{}' not in pages,
    'no automatic performance startup': 'start_proxy_performance_refresh()' not in main[main.index('async def startup'):main.index('async def shutdown')],
    'exact one proxy endpoint': 'record = proxy_repository.get_record(proxy_id)' in main and 'outbound.test_proxy_record(record)' in main,
    'failure has no fabricated timing': '"status": None' in main and '"ok": False' in main,
    'explicit proxy API': all(x in main for x in ['/api/proxy-catalog"', '/api/proxy-catalog/test', '/api/proxy-catalog/refresh']),
    'managed outbound selection present': all(x in pages for x in ['Managed outbound', 'nl-outbound-id', 'el-outbound-id']),
}
for k, v in checks.items():
    print(('PASS ' if v else 'FAIL ') + k)
if not all(checks.values()):
    sys.exit(1)
ast.parse(main); ast.parse(pages)
print('managed proxy UI contract (removed transport): PASS')
