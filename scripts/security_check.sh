#!/usr/bin/env bash
set -e

source "$(dirname "$0")/_venv.sh"

FAILED=0

echo ""
echo "=== Dependency CVE scan (pip-audit) ==="
# CVE-2026-137940: see the audit step in .github/workflows/ci.yml; keep the two in sync.
if ! pip-audit -r requirements.txt --ignore-vuln CVE-2026-137940; then
    FAILED=1
fi

echo ""
echo "=== Source security scan (bandit) ==="
# -ll = medium and high severity only; -ii = medium and high confidence only
if ! bandit -r backend/ -ll -ii; then
    FAILED=1
fi

echo ""
if [ $FAILED -ne 0 ]; then
    echo "Security check FAILED — see above."
    exit 1
else
    echo "Security check passed."
fi
