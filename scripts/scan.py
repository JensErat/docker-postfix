#!/usr/bin/env python3
"""Generate an SBOM and report vulnerability findings with Trivy.

The scanner is deliberately mandatory. Execution failures, malformed reports,
unknown severities, target mismatches, and invalid scanner/DB metadata fail
closed. CVE findings are report-only: HIGH/CRITICAL findings are retained in
``vuln.json``, ``result.txt``, ``scan-metadata.json``, and CI artifacts, but do
not block builds or publication. Live publish jobs use ``--image-src remote``
with a digest reference; dry runs use the exact image loaded into local Docker.
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from unittest import mock

KNOWN_SEVERITIES = ("UNKNOWN", "LOW", "MEDIUM", "HIGH", "CRITICAL")
REPORTED_SEVERITIES = ("CRITICAL", "HIGH")
POLICY = "report-only"
DIGEST_REFERENCE = re.compile(r"^.+@sha256:[0-9a-f]{64}$")


class ScanError(Exception):
    """An error that must prevent scanner output from being treated as valid."""


def reject_json_constant(value: str) -> None:
    raise ValueError(f"non-standard JSON constant {value!r}")


def load_json_object(path: Path, label: str) -> dict[str, Any]:
    try:
        data = json.loads(
            path.read_text(encoding="utf-8"),
            parse_constant=reject_json_constant,
        )
    except (OSError, UnicodeError, ValueError) as exc:
        raise ScanError(f"{label} is missing or unparseable: {exc}") from exc
    if not isinstance(data, dict):
        raise ScanError(f"{label} root is not an object")
    return data


def validate_sbom(data: Any) -> tuple[str, int]:
    if not isinstance(data, dict):
        raise ScanError("SBOM root is not an object")
    if "spdxVersion" in data:
        if not isinstance(data["spdxVersion"], str) or not data["spdxVersion"]:
            raise ScanError("SBOM has an invalid spdxVersion")
        packages = data.get("packages")
        if not isinstance(packages, list) or not packages or not all(isinstance(item, dict) for item in packages):
            raise ScanError("SPDX SBOM has an invalid or empty packages list")
        return "spdx", len(packages)
    if data.get("bomFormat") == "CycloneDX":
        components = data.get("components")
        if not isinstance(components, list) or not components or not all(isinstance(item, dict) for item in components):
            raise ScanError("CycloneDX SBOM has an invalid or empty components list")
        return "cyclonedx", len(components)
    raise ScanError("SBOM has an unrecognised schema")


def evaluate_report(data: Any) -> tuple[dict[str, int], list[dict[str, str]]]:
    """Return severity counts and HIGH/CRITICAL findings; findings are report-only."""
    if not isinstance(data, dict):
        raise ScanError("vulnerability report root is not an object")
    if type(data.get("SchemaVersion")) is not int or data["SchemaVersion"] < 1:
        raise ScanError("vulnerability report has an invalid SchemaVersion")
    if not isinstance(data.get("Metadata"), dict):
        raise ScanError("vulnerability report has no Metadata object")
    results = data.get("Results")
    if not isinstance(results, list) or not results:
        raise ScanError("vulnerability report has no non-empty Results list")

    counts = {severity: 0 for severity in KNOWN_SEVERITIES}
    reported: list[dict[str, str]] = []
    for result in results:
        if not isinstance(result, dict):
            raise ScanError("vulnerability report contains a non-object result")
        target = result.get("Target")
        if not isinstance(target, str) or not target:
            raise ScanError("vulnerability result has no Target")
        if "Vulnerabilities" not in result:
            continue
        vulnerabilities = result["Vulnerabilities"]
        if not isinstance(vulnerabilities, list):
            raise ScanError(f"vulnerability result {target!r} has an invalid Vulnerabilities list")
        for vulnerability in vulnerabilities:
            if not isinstance(vulnerability, dict):
                raise ScanError(f"vulnerability result {target!r} contains a non-object finding")
            identifier = vulnerability.get("VulnerabilityID")
            severity = vulnerability.get("Severity")
            if not isinstance(identifier, str) or not identifier:
                raise ScanError(f"vulnerability result {target!r} contains a finding without VulnerabilityID")
            if not isinstance(severity, str) or severity.upper() not in counts:
                raise ScanError(
                    f"vulnerability {identifier!r} has unknown severity {severity!r}; refusing to assume it is safe"
                )
            severity = severity.upper()
            counts[severity] += 1
            if severity in REPORTED_SEVERITIES:
                reported.append({"id": identifier, "severity": severity, "target": target})
    return counts, reported


def split_digest_reference(reference: str) -> tuple[str, str]:
    repository, digest = reference.rsplit("@", 1)
    # A tag may precede the digest. Ignore it when comparing repository names,
    # while preserving registry ports because their colon precedes the slash.
    last_slash = repository.rfind("/")
    last_colon = repository.rfind(":")
    if last_colon > last_slash:
        repository = repository[:last_colon]
    return repository, digest


def validate_report_target(data: dict[str, Any], image: str) -> dict[str, Any]:
    metadata = data["Metadata"]
    reference = metadata.get("Reference")
    if not isinstance(reference, str) or not reference:
        raise ScanError("vulnerability report has no Reference target")
    repo_digests = metadata.get("RepoDigests", [])
    if not isinstance(repo_digests, list) or not all(isinstance(item, str) for item in repo_digests):
        raise ScanError("vulnerability report has an invalid RepoDigests list")

    target: dict[str, Any] = {"reference": reference, "repo_digests": repo_digests}
    if "@sha256:" not in image:
        return target

    requested_repository, requested_digest = split_digest_reference(image)
    # When Reference carries a digest it is authoritative; a contradictory
    # RepoDigests entry must not be able to rescue a report for another target.
    candidates = [reference] if "@" in reference else repo_digests
    for candidate in candidates:
        if "@" not in candidate:
            continue
        repository, digest = split_digest_reference(candidate)
        if repository == requested_repository and digest == requested_digest:
            target["requested_digest"] = requested_digest
            target["digest_matched"] = True
            return target
    raise ScanError(
        f"vulnerability report target does not match requested {requested_repository}@{requested_digest}"
    )


def parse_db_timestamp(value: Any, field: str) -> datetime:
    if not isinstance(value, str) or not value:
        raise ScanError(f"vulnerability database metadata has an invalid {field}")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ScanError(f"vulnerability database metadata has an invalid {field}: {exc}") from exc
    if parsed.tzinfo is None:
        raise ScanError(f"vulnerability database metadata {field} has no timezone")
    return parsed.astimezone(timezone.utc)


def read_vulnerability_db(cache_dir: Path) -> dict[str, Any]:
    data = load_json_object(cache_dir / "db" / "metadata.json", "vulnerability database metadata")
    if type(data.get("Version")) is not int or data["Version"] < 1:
        raise ScanError("vulnerability database metadata has an invalid Version")
    updated_at = parse_db_timestamp(data.get("UpdatedAt"), "UpdatedAt")
    downloaded_at = parse_db_timestamp(data.get("DownloadedAt"), "DownloadedAt")
    next_update = None
    if "NextUpdate" in data:
        next_update = parse_db_timestamp(data["NextUpdate"], "NextUpdate")
    observed_at = datetime.now(timezone.utc)
    age_seconds = int((observed_at - updated_at).total_seconds())
    if age_seconds < 0:
        raise ScanError("vulnerability database UpdatedAt is in the future")
    return {
        "version": data["Version"],
        "updated_at": updated_at.isoformat(),
        "downloaded_at": downloaded_at.isoformat(),
        "next_update": next_update.isoformat() if next_update else None,
        "observed_at": observed_at.isoformat(),
        "age_seconds": age_seconds,
        "age_hours": round(age_seconds / 3600, 3),
    }


def write_json(path: Path, data: dict[str, Any]) -> None:
    path.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def result_text(metadata: dict[str, Any]) -> str:
    lines = [
        f"IMAGE_REF={metadata['image_ref']}",
        f"IMAGE_SOURCE={metadata['image_source']}",
        f"SCANNER={metadata['scanner']}",
        f"SCANNER_VERSION={metadata.get('scanner_version') or 'unknown'}",
        f"POLICY={POLICY}",
        f"STATUS={metadata['status']}",
    ]
    database = metadata.get("vulnerability_db")
    if isinstance(database, dict):
        lines.append(f"DB_UPDATED_AT={database['updated_at']}")
        lines.append(f"DB_AGE_SECONDS={database['age_seconds']}")
    findings = metadata.get("findings")
    if isinstance(findings, dict):
        lines.extend(f"{severity}={findings.get(severity, 0)}" for severity in KNOWN_SEVERITIES)
        lines.append(f"TOTAL={sum(findings.values())}")
    for finding in metadata.get("reported_findings", []):
        lines.append(
            f"REPORTED_ITEM={finding['severity']} {finding['id']} ({finding['target']})"
        )
    if metadata.get("error"):
        lines.append(f"ERROR={str(metadata['error']).replace(chr(10), ' ')}")
    return "\n".join(lines) + "\n"


def run_trivy(args: list[str], stdout_path: Path, stderr_path: Path) -> str:
    try:
        completed = subprocess.run(
            args,
            capture_output=True,
            text=True,
            timeout=360,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ScanError(f"Trivy execution failed: {exc}") from exc
    stdout_path.write_text(completed.stdout, encoding="utf-8")
    stderr_path.write_text(completed.stderr, encoding="utf-8")
    if completed.returncode != 0:
        detail = completed.stderr.strip().splitlines()
        suffix = f": {detail[-1]}" if detail else ""
        raise ScanError(f"Trivy exited with status {completed.returncode}{suffix}")
    return completed.stdout


def verify_scanner(trivy: str, outdir: Path) -> tuple[str, str]:
    output = run_trivy([trivy, "--version"], outdir / "version.log", outdir / "version.err")
    match = re.search(r"^Version:\s*(\S+)\s*$", output, re.MULTILINE)
    if not match:
        raise ScanError("could not parse Trivy version output")
    actual = match.group(1)
    expected = os.environ.get("TRIVY_VERSION", "").lstrip("v")
    if expected and actual != expected:
        raise ScanError(f"pinned Trivy version mismatch: expected {expected}, found {actual}")
    try:
        digest = hashlib.sha256(Path(trivy).read_bytes()).hexdigest()
    except OSError as exc:
        raise ScanError(f"could not hash the Trivy binary: {exc}") from exc
    expected_digest = os.environ.get("TRIVY_SHA256")
    if expected_digest and digest != expected_digest:
        raise ScanError(
            f"pinned Trivy binary checksum mismatch: expected {expected_digest}, found {digest}"
        )
    return actual, digest


def scan_image(image: str, outdir: Path, image_source: str, require_digest: bool) -> int:
    outdir.mkdir(parents=True, exist_ok=True)
    metadata: dict[str, Any] = {
        "format_version": 1,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "image_ref": image,
        "image_source": image_source,
        "require_digest": require_digest,
        "scanner": "trivy",
        "scanner_version": None,
        "policy": {
            "policy": POLICY,
            "fail_severities": [],
            "non_blocking_severities": list(KNOWN_SEVERITIES),
            "reported_severities": list(REPORTED_SEVERITIES),
            "ignore_unfixed": False,
            "ignorefile": False,
        },
        "status": "running",
    }
    write_json(outdir / "scan-metadata.json", metadata)

    try:
        if image_source not in {"docker", "remote"}:
            raise ScanError(f"unsupported Trivy image source: {image_source}")
        if require_digest and not DIGEST_REFERENCE.fullmatch(image):
            raise ScanError("live scans require an exact repository@sha256:<64 hex> reference")
        if image_source == "remote" and not DIGEST_REFERENCE.fullmatch(image):
            raise ScanError("remote scans require an exact repository@sha256:<64 hex> reference")

        trivy = shutil.which("trivy")
        if not trivy:
            raise ScanError("Trivy is not installed or is not on PATH")
        metadata["scanner_version"], metadata["scanner_sha256"] = verify_scanner(trivy, outdir)
        cache_root = Path(os.environ.get("XDG_CACHE_HOME", str(Path.home() / ".cache")))
        cache_dir = Path(os.environ.get("TRIVY_CACHE_DIR", str(cache_root / "trivy"))).expanduser()

        common = [
            trivy,
            "image",
            "--config",
            "",
            "--cache-dir",
            str(cache_dir),
            "--image-src",
            image_source,
            "--scanners",
            "vuln",
            "--ignorefile",
            "",
            "--skip-version-check",
            "--no-progress",
            "--timeout",
            "5m",
        ]
        sbom_path = outdir / "sbom.json"
        vuln_path = outdir / "vuln.json"
        # A reused output directory must never allow a stale report to satisfy
        # the gate when Trivy returns success without writing a fresh file.
        for output in (sbom_path, vuln_path):
            try:
                output.unlink()
            except FileNotFoundError:
                pass
        run_trivy(
            common + ["--format", "spdx-json", "--output", str(sbom_path), image],
            outdir / "sbom.log",
            outdir / "sbom.err",
        )
        sbom = load_json_object(sbom_path, "SBOM")
        sbom_format, sbom_items = validate_sbom(sbom)
        metadata["sbom"] = {"file": sbom_path.name, "format": sbom_format, "items": sbom_items}

        run_trivy(
            common
            + [
                "--format",
                "json",
                "--output",
                str(vuln_path),
                "--exit-code",
                "0",
                "--severity",
                ",".join(KNOWN_SEVERITIES),
                image,
            ],
            outdir / "scan.log",
            outdir / "scan.err",
        )
        report = load_json_object(vuln_path, "vulnerability report")
        counts, reported = evaluate_report(report)
        metadata["report_target"] = validate_report_target(report, image)
        metadata["vulnerability_db"] = read_vulnerability_db(cache_dir)
        metadata["vulnerability_report"] = vuln_path.name
        metadata["findings"] = counts
        metadata["blocking_findings"] = []
        metadata["reported_findings"] = reported
        metadata["status"] = "reported" if reported else "passed"
        metadata["completed_at"] = datetime.now(timezone.utc).isoformat()
        write_json(outdir / "scan-metadata.json", metadata)
        (outdir / "result.txt").write_text(result_text(metadata), encoding="utf-8")
        print(result_text(metadata), end="")
        print(f"SBOM: valid {sbom_format} document ({sbom_items} items)")
        print(f"vulnerability scan: report-only ({sum(counts.values())} total findings; {len(reported)} HIGH/CRITICAL not blocking)")
        return 0
    except ScanError as exc:
        metadata["status"] = "error"
        metadata["error"] = str(exc)
        metadata["completed_at"] = datetime.now(timezone.utc).isoformat()
        write_json(outdir / "scan-metadata.json", metadata)
        (outdir / "result.txt").write_text(result_text(metadata), encoding="utf-8")
        print(f"vulnerability scan: fail closed: {exc}", file=sys.stderr)
        return 1


class ScanTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="postfix-scan-test-")
        self.root = Path(self.temp.name)
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.args_log = self.root / "args.jsonl"
        self.trivy = self.bin / "trivy"
        self.trivy.write_text(
            """#!/usr/bin/env python3
import json
import os
from pathlib import Path
import sys

args = sys.argv[1:]
with Path(os.environ["FAKE_ARGS_LOG"]).open("a", encoding="utf-8") as stream:
    stream.write(json.dumps(args) + "\\n")
if "--version" in args:
    print("Version: " + os.environ.get("FAKE_TRIVY_VERSION", "0.76.2"))
    raise SystemExit(0)
mode = os.environ.get("FAKE_TRIVY_MODE", "ok")
if mode == "error" or (mode == "error-report" and "spdx-json" not in args):
    print("simulated scanner failure", file=sys.stderr)
    raise SystemExit(7)
output = Path(args[args.index("--output") + 1])
if (mode == "malformed" and "spdx-json" in args) or (mode == "malformed-report" and "spdx-json" not in args):
    output.write_text("{", encoding="utf-8")
elif "spdx-json" in args:
    output.write_text(json.dumps({"spdxVersion": "SPDX-2.3", "packages": [{"name": "postfix"}]}), encoding="utf-8")
else:
    if mode != "missing-db":
        cache_dir = Path(args[args.index("--cache-dir") + 1])
        (cache_dir / "db").mkdir(parents=True, exist_ok=True)
        db_metadata = {
            "Version": 2,
            "UpdatedAt": os.environ.get("FAKE_DB_UPDATED_AT", "2026-01-01T00:00:00Z"),
            "DownloadedAt": "2026-01-02T00:00:00Z",
            "NextUpdate": "2026-01-03T00:00:00Z",
        }
        (cache_dir / "db" / "metadata.json").write_text(
            "{" if mode == "malformed-db" else json.dumps(db_metadata),
            encoding="utf-8",
        )
    vulnerabilities = []
    if mode == "findings":
        vulnerabilities = [{"VulnerabilityID": "CVE-TEST", "Severity": os.environ.get("FAKE_SEVERITY", "HIGH")}]
    reference = args[-1]
    if mode == "wrong-digest":
        reference = reference.rsplit("@", 1)[0] + "@sha256:" + "b" * 64
    metadata = {"ImageID": "sha256:test", "Reference": reference, "RepoDigests": [reference]}
    if mode == "missing-target":
        metadata.pop("Reference")
    result = {"Target": "debian:13"}
    if mode == "null-vulns":
        result["Vulnerabilities"] = None
    elif mode != "missing-vulnerabilities":
        result["Vulnerabilities"] = vulnerabilities
    output.write_text(json.dumps({
        "SchemaVersion": 2,
        "Metadata": metadata,
        "Results": [result],
    }), encoding="utf-8")
""",
            encoding="utf-8",
        )
        self.trivy.chmod(0o755)
        self.image = "ghcr.io/example/postfix@sha256:" + "a" * 64

    def tearDown(self) -> None:
        self.temp.cleanup()

    def run_scan(
        self,
        *,
        image: str | None = None,
        source: str = "remote",
        require_digest: bool = True,
        expected_sha: str | None = None,
    ) -> int:
        env = {
            "PATH": str(self.bin) + os.pathsep + os.environ.get("PATH", ""),
            "FAKE_ARGS_LOG": str(self.args_log),
            "TRIVY_VERSION": "v0.76.2",
            "TRIVY_SHA256": expected_sha or hashlib.sha256(self.trivy.read_bytes()).hexdigest(),
            "TRIVY_CACHE_DIR": str(self.root / "cache"),
        }
        outdir = self.root / "out"
        with mock.patch.dict(os.environ, env), contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            return scan_image(image or self.image, outdir, source, require_digest)

    def metadata(self) -> dict[str, Any]:
        return json.loads((self.root / "out" / "scan-metadata.json").read_text(encoding="utf-8"))

    def test_remote_digest_scan_passes_and_records_exact_reference(self) -> None:
        self.assertEqual(self.run_scan(), 0)
        metadata = self.metadata()
        self.assertEqual(metadata["status"], "passed")
        self.assertEqual(metadata["image_ref"], self.image)
        self.assertEqual(metadata["image_source"], "remote")
        self.assertEqual(metadata["scanner_version"], "0.76.2")
        self.assertEqual(metadata["scanner_sha256"], hashlib.sha256(self.trivy.read_bytes()).hexdigest())
        self.assertTrue(metadata["report_target"]["digest_matched"])
        self.assertEqual(metadata["report_target"]["requested_digest"], self.image.rsplit("@", 1)[1])
        self.assertEqual(metadata["vulnerability_db"]["updated_at"], "2026-01-01T00:00:00+00:00")
        self.assertGreaterEqual(metadata["vulnerability_db"]["age_seconds"], 0)
        calls = [json.loads(line) for line in self.args_log.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len(calls), 3)
        for call in calls[1:]:
            self.assertEqual(call[call.index("--image-src") + 1], "remote")
            self.assertEqual(call[-1], self.image)
            self.assertIn("--ignorefile", call)
            self.assertEqual(call[call.index("--ignorefile") + 1], "")

    def test_missing_scanner_fails_closed(self) -> None:
        with mock.patch.object(shutil, "which", return_value=None):
            self.assertEqual(self.run_scan(), 1)
        self.assertEqual(self.metadata()["status"], "error")
        self.assertIn("not installed", self.metadata()["error"])

    def test_scanner_execution_error_fails_closed(self) -> None:
        with mock.patch.dict(os.environ, {"FAKE_TRIVY_MODE": "error"}):
            self.assertEqual(self.run_scan(), 1)
        self.assertEqual(self.metadata()["status"], "error")
        self.assertIn("status 7", self.metadata()["error"])
        self.assertIn("simulated scanner failure", (self.root / "out" / "sbom.err").read_text(encoding="utf-8"))

    def test_malformed_output_fails_closed(self) -> None:
        with mock.patch.dict(os.environ, {"FAKE_TRIVY_MODE": "malformed"}):
            self.assertEqual(self.run_scan(), 1)
        self.assertEqual(self.metadata()["status"], "error")
        self.assertIn("unparseable", self.metadata()["error"])

    def test_malformed_vulnerability_report_fails_closed(self) -> None:
        with mock.patch.dict(os.environ, {"FAKE_TRIVY_MODE": "malformed-report"}):
            self.assertEqual(self.run_scan(), 1)
        self.assertEqual(self.metadata()["status"], "error")
        self.assertIn("vulnerability report is missing or unparseable", self.metadata()["error"])

    def test_vulnerability_scanner_execution_error_fails_closed(self) -> None:
        with mock.patch.dict(os.environ, {"FAKE_TRIVY_MODE": "error-report"}):
            self.assertEqual(self.run_scan(), 1)
        self.assertEqual(self.metadata()["status"], "error")
        self.assertIn("status 7", self.metadata()["error"])
        self.assertTrue((self.root / "out" / "sbom.json").is_file())
        self.assertIn("simulated scanner failure", (self.root / "out" / "scan.err").read_text(encoding="utf-8"))

    def test_explicit_null_vulnerabilities_fails_closed(self) -> None:
        with mock.patch.dict(os.environ, {"FAKE_TRIVY_MODE": "null-vulns"}):
            self.assertEqual(self.run_scan(), 1)
        self.assertEqual(self.metadata()["status"], "error")
        self.assertIn("invalid Vulnerabilities list", self.metadata()["error"])

    def test_missing_vulnerabilities_key_is_empty(self) -> None:
        with mock.patch.dict(os.environ, {"FAKE_TRIVY_MODE": "missing-vulnerabilities"}):
            self.assertEqual(self.run_scan(), 0)
        self.assertEqual(sum(self.metadata()["findings"].values()), 0)

    def test_report_digest_mismatch_fails_closed(self) -> None:
        with mock.patch.dict(os.environ, {"FAKE_TRIVY_MODE": "wrong-digest"}):
            self.assertEqual(self.run_scan(), 1)
        self.assertEqual(self.metadata()["status"], "error")
        self.assertIn("does not match requested", self.metadata()["error"])

    def test_missing_report_target_fails_closed(self) -> None:
        with mock.patch.dict(os.environ, {"FAKE_TRIVY_MODE": "missing-target"}):
            self.assertEqual(self.run_scan(), 1)
        self.assertIn("no Reference target", self.metadata()["error"])

    def test_missing_database_metadata_fails_closed(self) -> None:
        with mock.patch.dict(os.environ, {"FAKE_TRIVY_MODE": "missing-db"}):
            self.assertEqual(self.run_scan(), 1)
        self.assertEqual(self.metadata()["status"], "error")
        self.assertIn("vulnerability database metadata", self.metadata()["error"])

    def test_malformed_database_metadata_fails_closed(self) -> None:
        with mock.patch.dict(os.environ, {"FAKE_TRIVY_MODE": "malformed-db"}):
            self.assertEqual(self.run_scan(), 1)
        self.assertIn("unparseable", self.metadata()["error"])

    def test_future_database_timestamp_fails_closed(self) -> None:
        with mock.patch.dict(os.environ, {"FAKE_DB_UPDATED_AT": "2999-01-01T00:00:00Z"}):
            self.assertEqual(self.run_scan(), 1)
        self.assertIn("UpdatedAt is in the future", self.metadata()["error"])

    def test_high_and_critical_findings_reported_not_blocking_end_to_end(self) -> None:
        for severity in REPORTED_SEVERITIES:
            with self.subTest(severity=severity), mock.patch.dict(
                os.environ,
                {"FAKE_TRIVY_MODE": "findings", "FAKE_SEVERITY": severity},
            ):
                self.assertEqual(self.run_scan(), 0)
                self.assertEqual(self.metadata()["status"], "reported")
                self.assertEqual(self.metadata()["findings"][severity], 1)
                self.assertEqual(self.metadata()["blocking_findings"], [])
                self.assertEqual(self.metadata()["reported_findings"][0]["id"], "CVE-TEST")
                self.assertEqual(self.metadata()["policy"]["fail_severities"], [])
                self.assertEqual(self.metadata()["policy"]["policy"], POLICY)

    def test_pinned_version_mismatch_fails_closed(self) -> None:
        with mock.patch.dict(os.environ, {"FAKE_TRIVY_VERSION": "0.0.0"}):
            self.assertEqual(self.run_scan(), 1)
        self.assertIn("version mismatch", self.metadata()["error"])

    def test_pinned_binary_checksum_mismatch_fails_closed(self) -> None:
        self.assertEqual(self.run_scan(expected_sha="0" * 64), 1)
        self.assertIn("binary checksum mismatch", self.metadata()["error"])

    def test_live_scan_rejects_mutable_tag(self) -> None:
        self.assertEqual(self.run_scan(image="ghcr.io/example/postfix:latest"), 1)
        self.assertIn("exact repository@sha256", self.metadata()["error"])

    def test_dry_run_uses_local_image_without_digest(self) -> None:
        self.assertEqual(
            self.run_scan(image="ghcr.io/example/postfix:dry-run", source="docker", require_digest=False),
            0,
        )
        calls = [json.loads(line) for line in self.args_log.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(calls[1][calls[1].index("--image-src") + 1], "docker")

    def test_high_and_critical_findings_reported_not_blocking(self) -> None:
        for severity in REPORTED_SEVERITIES:
            with self.subTest(severity=severity):
                report = {
                    "SchemaVersion": 2,
                    "Metadata": {},
                    "Results": [
                        {
                            "Target": "debian:13",
                            "Vulnerabilities": [
                                {"VulnerabilityID": "CVE-TEST", "Severity": severity}
                            ],
                        }
                    ],
                }
                counts, reported = evaluate_report(report)
                self.assertEqual(counts[severity], 1)
                self.assertEqual(reported[0]["id"], "CVE-TEST")

    def test_lower_findings_are_reported_but_do_not_block(self) -> None:
        report = {
            "SchemaVersion": 2,
            "Metadata": {},
            "Results": [
                {
                    "Target": "debian:13",
                    "Vulnerabilities": [
                        {"VulnerabilityID": "CVE-LOW", "Severity": "LOW"},
                        {"VulnerabilityID": "CVE-MEDIUM", "Severity": "MEDIUM"},
                        {"VulnerabilityID": "CVE-UNKNOWN", "Severity": "UNKNOWN"},
                    ],
                }
            ],
        }
        counts, reported = evaluate_report(report)
        self.assertEqual(sum(counts.values()), 3)
        self.assertEqual(reported, [])

    def test_unknown_severity_and_malformed_results_fail_closed(self) -> None:
        reports = [
            {"SchemaVersion": 2, "Metadata": {}, "Results": []},
            {"SchemaVersion": 2, "Metadata": {}, "Results": [{"Target": "debian:13", "Vulnerabilities": [{"VulnerabilityID": "CVE-X", "Severity": "SEVERE"}]}]},
            {"SchemaVersion": 2, "Metadata": {}, "Results": [{"Target": "debian:13", "Vulnerabilities": {}}]},
            {"SchemaVersion": 2, "Metadata": {}, "Results": [{"Target": "debian:13", "Vulnerabilities": None}]},
            {"SchemaVersion": 2, "Results": []},
        ]
        for report in reports:
            with self.subTest(report=report), self.assertRaises(ScanError):
                evaluate_report(report)

    def test_report_target_matches_digest_and_ignores_tag(self) -> None:
        digest = "a" * 64
        report = {
            "Metadata": {
                "Reference": f"ghcr.io/example/postfix:latest@sha256:{digest}",
                "RepoDigests": [],
            }
        }
        target = validate_report_target(report, f"ghcr.io/example/postfix@sha256:{digest}")
        self.assertTrue(target["digest_matched"])

    def test_report_target_rejects_different_repository(self) -> None:
        digest = "a" * 64
        report = {
            "Metadata": {
                "Reference": f"ghcr.io/example/other@sha256:{digest}",
                "RepoDigests": [],
            }
        }
        with self.assertRaises(ScanError):
            validate_report_target(report, f"ghcr.io/example/postfix@sha256:{digest}")

    def test_report_target_rejects_non_list_repo_digests(self) -> None:
        report = {"Metadata": {"Reference": "ghcr.io/example/postfix:latest", "RepoDigests": None}}
        with self.assertRaises(ScanError):
            validate_report_target(report, "ghcr.io/example/postfix:latest")

    def test_report_target_rejects_contradictory_repo_digest(self) -> None:
        digest = "a" * 64
        report = {
            "Metadata": {
                "Reference": f"ghcr.io/example/postfix@sha256:{'b' * 64}",
                "RepoDigests": [f"ghcr.io/example/postfix@sha256:{digest}"],
            }
        }
        with self.assertRaises(ScanError):
            validate_report_target(report, f"ghcr.io/example/postfix@sha256:{digest}")

    def test_sbom_schema_validation(self) -> None:
        self.assertEqual(validate_sbom({"spdxVersion": "SPDX-2.3", "packages": [{"name": "postfix"}]}), ("spdx", 1))
        self.assertEqual(validate_sbom({"bomFormat": "CycloneDX", "components": [{"name": "postfix"}]}), ("cyclonedx", 1))
        invalid = (
            {},
            {"spdxVersion": "SPDX-2.3", "packages": []},
            {"spdxVersion": "SPDX-2.3", "packages": {}},
            {"bomFormat": "CycloneDX", "components": []},
            {"bomFormat": "CycloneDX", "components": None},
        )
        for document in invalid:
            with self.subTest(document=document), self.assertRaises(ScanError):
                validate_sbom(document)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--image")
    parser.add_argument("--output-dir", type=Path)
    parser.add_argument("--image-source", choices=("docker", "remote"), default=os.environ.get("SCAN_IMAGE_SOURCE", "docker"))
    parser.add_argument("--require-digest", action="store_true", default=os.environ.get("SCAN_REQUIRE_DIGEST") == "true")
    parser.add_argument("--self-test", action="store_true")
    args = parser.parse_args()
    if args.self_test:
        suite = unittest.defaultTestLoader.loadTestsFromTestCase(ScanTests)
        result = unittest.TextTestRunner(verbosity=2).run(suite)
        return 0 if result.wasSuccessful() else 1
    if not args.image or args.output_dir is None:
        parser.error("--image and --output-dir are required unless --self-test is used")
    return scan_image(args.image, args.output_dir, args.image_source, args.require_digest)


if __name__ == "__main__":
    raise SystemExit(main())
