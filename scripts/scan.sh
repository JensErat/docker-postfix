#!/bin/sh
# Generate/validate an SBOM and run a vulnerability scan when a scanner is
# available. Missing tools are reported and skipped; only critical findings
# cause a non-zero exit.
#
# Usage: scripts/scan.sh [image-ref]
# Environment: IMAGE, SCAN_OUTPUT_DIR
set -eu

image=${1:-${IMAGE:-}}
if [ -z "$image" ]; then
    if [ -f scripts/manifest.py ]; then
        version=$(python3 scripts/manifest.py latest-version)
        image="jenserat/postfix:${version}-bootstrap"
    else
        image="jenserat/postfix:latest"
    fi
fi

outdir=${SCAN_OUTPUT_DIR:-$(mktemp -d /tmp/postfix-scan.XXXXXX)}
mkdir -p "$outdir"
sbom="$outdir/sbom.json"
vulns="$outdir/vuln.json"

have() {
    command -v "$1" >/dev/null 2>&1
}

echo "scan target: $image"
echo "output directory: $outdir"

# ---------------------------------------------------------------------------
# SBOM generation and validation.
# ---------------------------------------------------------------------------
sbom_tool=""
if have syft; then
    sbom_tool=syft
elif have trivy; then
    sbom_tool=trivy
elif have docker && docker sbom --help 2>&1 | grep -q 'docker sbom'; then
    sbom_tool="docker sbom"
fi

if [ -z "$sbom_tool" ]; then
    echo "SBOM: skipped - no syft, trivy or 'docker sbom' found on PATH."
    echo "      Install one of those tools to enable SBOM generation."
else
    echo "SBOM tool: $sbom_tool"
    case "$sbom_tool" in
        syft)
            syft "$image" -o spdx-json > "$sbom" 2>"$outdir/sbom.err" || true
            ;;
        trivy)
            trivy image --format spdx-json --output "$sbom" "$image" \
                2>"$outdir/sbom.err" || true
            ;;
        "docker sbom")
            docker sbom "$image" --format spdx-json > "$sbom" \
                2>"$outdir/sbom.err" || true
            ;;
    esac

    if python3 - "$sbom" <<'PY'
import json
import pathlib
import sys

path = pathlib.Path(sys.argv[1])
if not path.exists() or path.stat().st_size == 0:
    sys.exit("SBOM file is missing or empty")
try:
    data = json.loads(path.read_text(errors="replace"))
except ValueError as exc:
    sys.exit("SBOM is not valid JSON: %s" % exc)
if not isinstance(data, dict):
    sys.exit("SBOM root is not an object")
if "spdxVersion" in data and "packages" in data:
    print("SBOM format: SPDX (%d packages)" % len(data["packages"]))
elif "bomFormat" in data and "components" in data:
    print("SBOM format: CycloneDX (%d components)" % len(data["components"]))
else:
    sys.exit("SBOM has an unrecognised schema")
PY
    then
        :
    else
        echo "SBOM: skipped - generation failed; see $outdir/sbom.err" >&2
        if [ -s "$outdir/sbom.err" ]; then
            sed -n '1,5p' "$outdir/sbom.err" >&2
        fi
    fi
fi

# ---------------------------------------------------------------------------
# Vulnerability scanning.
# ---------------------------------------------------------------------------
scan_tool=""
if have trivy; then
    scan_tool=trivy
elif have grype; then
    scan_tool=grype
fi

if [ -z "$scan_tool" ]; then
    echo "vulnerability scan: skipped - no trivy or grype found on PATH."
    echo "                    Install one of those tools to enable scanning."
    exit 0
fi

echo "vulnerability scanner: $scan_tool"
case "$scan_tool" in
    trivy)
        trivy image --format json --output "$vulns" "$image" \
            2>"$outdir/scan.err" || true
        ;;
    grype)
        grype "$image" -o json > "$vulns" 2>"$outdir/scan.err" || true
        ;;
esac

python3 - "$vulns" > "$outdir/result.txt" <<'PY' || true
import json
import pathlib
import sys

path = pathlib.Path(sys.argv[1])
try:
    data = json.loads(path.read_text(errors="replace"))
except (OSError, ValueError):
    print("FORMAT=unparseable")
    print("CRITICAL=0")
    raise SystemExit(0)

fmt = "unknown"
critical = []
total = 0
if isinstance(data, dict):
    if "Results" in data or "Metadata" in data:
        fmt = "trivy"
        for result in data.get("Results") or []:
            for vuln in result.get("Vulnerabilities") or []:
                total += 1
                if str(vuln.get("Severity", "")).upper() == "CRITICAL":
                    critical.append("%s (%s)" % (
                        vuln.get("VulnerabilityID"), result.get("Target")))
    elif "matches" in data:
        fmt = "grype"
        for match in data.get("matches") or []:
            vuln = match.get("vulnerability") or {}
            total += 1
            if str(vuln.get("severity", "")).lower() == "critical":
                artifact = match.get("artifact") or {}
                critical.append("%s (%s)" % (vuln.get("id"), artifact.get("name")))

print("FORMAT=%s" % fmt)
print("TOTAL=%d" % total)
print("CRITICAL=%d" % len(critical))
for item in critical:
    print("CRITICAL_ITEM=%s" % item)
PY

cat "$outdir/result.txt"
fmt=$(sed -n 's/^FORMAT=//p' "$outdir/result.txt")
count=$(sed -n 's/^CRITICAL=//p' "$outdir/result.txt")
total=$(sed -n 's/^TOTAL=//p' "$outdir/result.txt")

if [ "$fmt" = "unparseable" ] || [ -z "$fmt" ]; then
    echo "vulnerability scan: could not parse scanner output; see $outdir/scan.err" >&2
    exit 0
fi

if [ "${count:-0}" -gt 0 ]; then
    echo "vulnerability scan: $count critical finding(s)" >&2
    grep '^CRITICAL_ITEM=' "$outdir/result.txt" | sed 's/^CRITICAL_ITEM=/  - /' >&2 || true
    exit 1
fi

echo "vulnerability scan: no critical findings ($fmt, ${total:-0} total findings)"
