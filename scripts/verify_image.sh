#!/bin/bash
# Verify a built AegisForge image end to end and write evidence to OUT.
#   IMAGE=aegisforge-api:rc3 OUT=test_output/image_rc3 bash scripts/verify_image.sh
# Checks: identity, installed closure == constraints-runtime.txt, no build tooling,
# non-root user, pip/setuptools versions, pip-audit of the installed closure
# (PIP_AUDIT=<python with pip-audit>), CycloneDX SBOM and Trivy OS+Python scan.
# Exit code is non-zero if any check FAILS; scanner findings are reported, never hidden.
set -uo pipefail
: "${IMAGE:?}" "${OUT:?}"
mkdir -p "$OUT"
fail=0
WOUT=$(cygpath -w "$PWD/$OUT" 2>/dev/null || echo "$PWD/$OUT")
docker image inspect "$IMAGE" --format 'id={{.Id}} created={{.Created}} size={{.Size}} user={{.Config.User}}' > "$OUT/identity.txt" || exit 2
cat "$OUT/identity.txt"
# Read installed distributions with importlib.metadata (works with or without pip in the image).
docker run --rm --entrypoint python "$IMAGE" -c "import importlib.metadata as m; print(*sorted({d.metadata['Name']+'=='+d.version for d in m.distributions()}), sep=chr(10))" 2>/dev/null | grep -vi '^aegisforge' | sort > "$OUT/freeze_all.txt"
# Packaging tooling (pip, setuptools, wheel) is not part of the application closure; it is
# checked separately against minimum versions below instead of being silently ignored.
grep -viE '^(pip|setuptools|wheel)==' "$OUT/freeze_all.txt" > "$OUT/freeze.txt"
python - "$OUT/freeze_all.txt" <<'PY' || fail=1
import re, sys
seen = {}
for line in open(sys.argv[1]):
    m = re.match(r"^(pip|setuptools|wheel)==(\S+)", line.strip(), re.I)
    if m:
        seen[m.group(1).lower()] = m.group(2)
mins = {"pip": (26, 2)} if "pip" in seen else {}  # pip is removed at runtime; if present it must be >= 26.2
print(f"INFO tooling pip=={seen.get('pip', 'absent')}")
bad = False
for name, minimum in mins.items():
    v = seen.get(name)
    ok = v is not None and tuple(int(x) for x in v.split(".")[:2]) >= minimum
    print(("PASS" if ok else "FAIL") + f" tooling {name}=={v} (required >= {'.'.join(map(str, minimum))})")
    bad |= not ok
print(f"INFO tooling setuptools=={seen.get('setuptools', 'absent')} wheel=={seen.get('wheel', 'absent')}")
if "setuptools" in seen and tuple(int(x) for x in seen["setuptools"].split(".")[:2]) < (78, 1):
    print(f"FAIL tooling setuptools=={seen['setuptools']} is affected by CVE-2025-47273"); bad = True
sys.exit(1 if bad else 0)
PY
grep '==' constraints-runtime.txt | sort > "$OUT/constraints.txt"
if diff -q "$OUT/constraints.txt" "$OUT/freeze.txt" >/dev/null; then echo "PASS closure: $(wc -l < "$OUT/freeze.txt") packages == constraints"; else echo "FAIL closure differs"; diff "$OUT/constraints.txt" "$OUT/freeze.txt" | head; fail=1; fi
docker run --rm --entrypoint sh "$IMAGE" -c '
  bad=0
  for b in gcc cc g++ make ld as; do command -v $b >/dev/null 2>&1 && { echo "FAIL tool present: $b"; bad=1; }; done
  for p in build-essential gcc linux-libc-dev binutils libc6-dev make; do dpkg -s $p >/dev/null 2>&1 && { echo "FAIL package present: $p"; bad=1; }; done
  [ "$(id -u)" != "0" ] || { echo "FAIL runs as root"; bad=1; }
  echo "INFO dpkg packages: $(dpkg -l | grep -c ^ii); pip $(command -v pip >/dev/null && pip --version | cut -d" " -f2 || echo absent); uid $(id -u)"
  [ $bad = 0 ] && echo "PASS no build tooling, non-root"; exit $bad' || fail=1
if [ -n "${PIP_AUDIT:-}" ]; then
  if "$PIP_AUDIT" -m pip_audit -r "$OUT/freeze.txt" --no-deps --disable-pip -f json -o "$OUT/pip_audit.json" >/dev/null 2>&1; then echo "PASS pip-audit: no known vulnerabilities in the installed closure"; else echo "FAIL pip-audit reported vulnerabilities (see pip_audit.json)"; fail=1; fi
fi
MSYS_NO_PATHCONV=1 docker run --rm -v //var/run/docker.sock:/var/run/docker.sock -v "$WOUT:/out" aquasec/trivy:latest image --quiet --timeout 20m --format cyclonedx --output /out/sbom.cdx.json "$IMAGE" && echo "INFO sbom written"
MSYS_NO_PATHCONV=1 docker run --rm -v //var/run/docker.sock:/var/run/docker.sock -v "$WOUT:/out" aquasec/trivy:latest image --quiet --timeout 20m --scanners vuln --format json --output /out/trivy.json "$IMAGE" && echo "INFO trivy scan written"
python - "$(cygpath -w "$OUT" 2>/dev/null || echo "$OUT")" <<'PY'
import collections, json, os, sys
out = sys.argv[1]
d = json.load(open(os.path.join(out, "trivy.json"), encoding="utf-8"))
img = json.load(open(os.path.join(out, "sbom.cdx.json"), encoding="utf-8"))
sbom_ref = json.dumps(img.get("metadata", {}).get("component", {}))
image_id = d["Metadata"]["ImageID"]
print(("PASS" if image_id.split(":")[1][:12] in sbom_ref or image_id in sbom_ref else "WARN") + f" sbom subject refers to {image_id[:19]}")
summary = {}
for r in d.get("Results", []):
    vs = r.get("Vulnerabilities") or []
    summary[r.get("Class")] = {"total": len(vs), "fixable": sum(1 for v in vs if v.get("FixedVersion")),
                               "by_severity": dict(collections.Counter(v["Severity"] for v in vs)),
                               "by_status": dict(collections.Counter(v.get("Status", "") for v in vs))}
json.dump({"image_id": image_id, "os": d["Metadata"].get("OS"), "scanned_at": d.get("CreatedAt"), "summary": summary},
          open(os.path.join(out, "trivy_summary.json"), "w"), indent=2)
print("INFO trivy summary:", json.dumps(summary))
fixable = sum(v["fixable"] for v in summary.values())
crit = sum(v["by_severity"].get("CRITICAL", 0) for v in summary.values())
print(("PASS" if fixable == 0 else "FAIL") + f" fixable findings: {fixable}; CRITICAL: {crit}")
sys.exit(1 if fixable else 0)
PY
[ $? = 0 ] || fail=1
echo "overall: $([ $fail = 0 ] && echo PASS || echo FAIL)"
exit $fail
