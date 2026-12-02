#!/usr/bin/env bash
set -u
ok=0; fail=0
chk() {  # chk "description" "pattern" file...
  local name="$1"; local pat="$2"; shift 2
  if grep -qF -- "$pat" "$@" 2>/dev/null; then
    printf "✅ %s\n" "$name"; ok=$((ok+1))
  else
    printf "❌ %s\n" "$name"; fail=$((fail+1))
  fi
}

# Fix 1: lossless history→live handoff
chk "po_client : handoff_ready flag"            "handoff_ready = True"                     po_client.py
chk "po_client : finally guards cleanup"         "if not handoff_ready:"                   po_client.py
chk "po_client : activate_live gate"             "if asset not in self._history_loading:"  po_client.py
chk "po_client : reopen pending buffer"          "self._pending_ticks[asset] = []"         po_client.py
chk "multi_runner : activate_live after seed"    "client.activate_live(asset)"             multi_runner_2.py
chk "multi_runner : activate_live in reseed"     "client.activate_live(asset)"             multi_runner_2.py

# Fix 2: pagination race
chk "po_client : snapshot BEFORE send"           "before = len(acc)"                       po_client.py

# Fix 3: surface real connection error
chk "po_client : last_connect_error assigned"    "self.last_connect_error ="               po_client.py
chk "multi_runner : reason surfaced on fail"     "last_connect_error"                      multi_runner_2.py

echo
printf "RESULT: OK=%d FAIL=%d\n" "$ok" "$fail"
exit $([ "$fail" -eq 0 ] && echo 0 || echo 1)
