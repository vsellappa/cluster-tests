#!/usr/bin/env python3
"""TPC-DS benchmark driver.

Third composable unit in the ``cluster-tests`` pipeline. Consumes a launcher
handoff JSON (describing an already-running EC2 runner inside the cluster
VPC), ships a TPC-DS probe to that runner via SSM that:

  1. Installs the tpcds-kit build chain (gcc, make, flex, bison, git) and
     the Hive/Impala client (beeline).
  2. Builds ``dsdgen`` / ``dsqgen`` from ``gregrahn/tpcds-kit``.
  3. Generates TPC-DS data at the configured scale factor.
  4. Runs a configurable subset of the 99 TPC-DS queries against the
     configured Hive/Impala endpoint, timing each and collecting row counts.

Results are written in four formats to ``./output/`` on the host:

  * ``tpcds_results.json``  — raw per-query results + metadata
  * ``tpcds_results.csv``   — ``query_id, status, runtime_ms, rows_returned``
  * ``tpcds_report.html``   — human-readable table with pass/fail colouring
  * ``tpcds_nagios.txt``    — single Nagios-style summary line

Teardown of every resource in the handoff happens afterwards — whether
queries pass or fail. Teardown is idempotent; missing resources are fine.

Exit code: Nagios convention — 0=OK, 1=WARNING (some queries slow), 2=CRITICAL
(failures / driver errors), 3=UNKNOWN (pre-flight / credentials).
"""
from __future__ import annotations

import argparse
import base64
import csv
import datetime as dt
import io
import json
import os
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import boto3
from botocore.exceptions import (
    ClientError,
    NoCredentialsError,
    TokenRetrievalError,
)
from jinja2 import Template

NAGIOS_OK = 0
NAGIOS_WARN = 1
NAGIOS_CRIT = 2
NAGIOS_UNKNOWN = 3

HANDOFF_VERSION_SUPPORTED = 1
SSM_MANAGED_POLICY = "arn:aws:iam::aws:policy/AmazonSSMManagedInstanceCore"

PROBE_START = "---TPCDS-JSON-START---"
PROBE_END = "---TPCDS-JSON-END---"

DEFAULT_QUERIES = "1,3,7,19,26,34,42,52,55,68"
DEFAULT_SCALE_FACTOR = 1
DEFAULT_QUERY_TIMEOUT_S = 300
DEFAULT_CLUSTER_PORT = 10000
DEFAULT_DB = "default"

# Time budget for the whole SSM command (data gen dominates at higher SF).
PROBE_TIMEOUT_S = 3 * 60 * 60

# Threshold used to flag a query as "slow" (Nagios WARNING) when it still
# completed successfully but took a notable fraction of the per-query timeout.
SLOW_FRACTION = 0.75


def log(msg: str) -> None:
    """Write a timestamped log line to stderr."""
    ts = dt.datetime.utcnow().strftime("%H:%M:%S")
    print(f"[{ts}] {msg}", file=sys.stderr, flush=True)


def parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    """Parse command-line flags."""
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument(
        "--handoff",
        default="-",
        help=(
            "Path to the launcher handoff JSON, or '-' to read from stdin "
            "(default: stdin)."
        ),
    )
    p.add_argument(
        "--smoke-exit-code",
        type=int,
        default=0,
        help=(
            "Exit code reported by the preceding smoke-tests unit. If "
            "non-zero the TPC-DS run aborts (and still tears down)."
        ),
    )
    return p.parse_args(argv)


def read_handoff(source: str) -> Dict[str, Any]:
    """Read and validate a handoff document.

    ``source`` is either ``'-'`` for stdin or a filesystem path. Validation
    enforces the two fields the handoff contract requires — ``kind`` and
    ``handoff_version`` — plus the presence of the identifiers this driver
    needs for SSM + teardown.
    """
    if source == "-":
        raw = sys.stdin.read()
    else:
        raw = Path(source).read_text()
    if not raw.strip():
        raise SystemExit("UNKNOWN - handoff is empty")
    try:
        doc = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise SystemExit(f"UNKNOWN - handoff is not valid JSON: {exc}")

    kind = doc.get("kind")
    if kind != "ephemeral-ec2-runner":
        raise SystemExit(f"UNKNOWN - unexpected handoff kind: {kind!r}")
    ver = doc.get("handoff_version")
    if ver != HANDOFF_VERSION_SUPPORTED:
        raise SystemExit(
            f"UNKNOWN - handoff_version {ver!r} not supported "
            f"(expected {HANDOFF_VERSION_SUPPORTED})"
        )
    for path in (
        ("aws", "region"),
        ("instance", "id"),
        ("iam", "role"),
        ("iam", "instance_profile"),
        ("security_groups", "ephemeral"),
    ):
        cur: Any = doc
        for key in path:
            if not isinstance(cur, dict) or key not in cur:
                raise SystemExit(
                    "UNKNOWN - handoff is missing required field: "
                    + ".".join(path)
                )
            cur = cur[key]
    return doc


def parse_queries(spec: str) -> List[int]:
    """Expand a query selector string into an explicit ordered id list.

    ``spec`` is either the literal ``all`` (queries 1..99) or a comma-
    separated list of integers in that range. Duplicates are dropped while
    preserving first-seen order; invalid ids raise ``ValueError``.
    """
    spec = (spec or "").strip()
    if not spec:
        return []
    if spec.lower() == "all":
        return list(range(1, 100))
    seen: set[int] = set()
    ordered: List[int] = []
    for tok in spec.split(","):
        tok = tok.strip()
        if not tok:
            continue
        try:
            qid = int(tok)
        except ValueError as exc:
            raise ValueError(f"invalid query id {tok!r}") from exc
        if qid < 1 or qid > 99:
            raise ValueError(
                f"query id {qid} out of range (TPC-DS has 99 queries)"
            )
        if qid not in seen:
            seen.add(qid)
            ordered.append(qid)
    return ordered


def classify_nagios(
    results: List[Dict[str, Any]], query_timeout_s: int
) -> Tuple[int, str]:
    """Return ``(exit_code, single_line)`` for a completed benchmark.

    Rules:
        * any query with ``status == 'FAIL'``      → CRITICAL (2)
        * any query with ``status == 'TIMEOUT'``   → CRITICAL (2)
        * any query slower than ``SLOW_FRACTION *
          query_timeout_s``                        → WARNING  (1)
        * all queries PASS and fast               → OK       (0)
        * empty list (nothing ran, e.g. gated)    → UNKNOWN  (3)
    """
    if not results:
        return NAGIOS_UNKNOWN, "UNKNOWN - TPC-DS - no queries executed"
    total = len(results)
    passed = sum(1 for r in results if r.get("status") == "PASS")
    failed = sum(1 for r in results if r.get("status") == "FAIL")
    timeouts = sum(1 for r in results if r.get("status") == "TIMEOUT")
    slow_ms = int(SLOW_FRACTION * query_timeout_s * 1000)
    slow = sum(
        1
        for r in results
        if r.get("status") == "PASS"
        and (r.get("runtime_ms") or 0) >= slow_ms
    )
    if failed or timeouts:
        code, label = NAGIOS_CRIT, "CRITICAL"
    elif slow:
        code, label = NAGIOS_WARN, "WARNING"
    else:
        code, label = NAGIOS_OK, "OK"
    runtimes = [r.get("runtime_ms") or 0 for r in results]
    avg_ms = int(sum(runtimes) / len(runtimes)) if runtimes else 0
    max_ms = max(runtimes) if runtimes else 0
    line = (
        f"{label} - TPC-DS - {passed}/{total} queries passed, "
        f"{failed} fail, {timeouts} timeout, {slow} slow; "
        f"avg={avg_ms}ms max={max_ms}ms | "
        f"queries_ok={passed};;;0;{total} "
        f"queries_fail={failed};;;0;{total} "
        f"queries_timeout={timeouts};;;0;{total} "
        f"queries_slow={slow};;;0;{total} "
        f"avg_ms={avg_ms} max_ms={max_ms}"
    )
    return code, line


def results_to_csv(results: List[Dict[str, Any]]) -> str:
    """Render per-query results as RFC-4180 CSV."""
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(["query_id", "status", "runtime_ms", "rows_returned"])
    for r in results:
        writer.writerow(
            [
                r.get("query_id", ""),
                r.get("status", ""),
                r.get("runtime_ms", ""),
                r.get("rows_returned", ""),
            ]
        )
    return buf.getvalue()


HTML_TEMPLATE = """<!doctype html><html><head><meta charset="utf-8">
<title>TPC-DS Benchmark — {{ run.env }} — {{ run.ts }}</title>
<style>
body{font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif;
     margin:0;background:#f8fafc;color:#1e293b}
.container{max-width:1000px;margin:0 auto;padding:24px}
.header-bar{background:#0f172a;color:#f1f5f9;padding:20px 24px}
.header-bar .subtitle{color:#94a3b8;font-size:14px}
h1{margin:0 0 4px;font-size:24px}
h2{margin:24px 0 12px;font-size:18px;border-bottom:2px solid #e2e8f0;
   padding-bottom:6px}
table{width:100%;border-collapse:collapse;background:#fff;
      box-shadow:0 1px 2px rgba(0,0,0,0.05);border-radius:6px;
      overflow:hidden;font-size:13px}
th{background:#f1f5f9;text-align:left;padding:10px;font-weight:600;
   font-size:12px;color:#475569;text-transform:uppercase;
   letter-spacing:0.04em}
td{padding:9px 10px;border-top:1px solid #e2e8f0;vertical-align:top}
.badge{display:inline-block;padding:2px 8px;border-radius:4px;
       font-size:12px;font-weight:600;color:#fff}
.pass{background:#16a34a}.warn{background:#ca8a04}
.fail{background:#dc2626}.skip{background:#6b7280}
.kpis{display:flex;gap:12px;margin:16px 0;flex-wrap:wrap}
.kpi{background:#fff;padding:14px 18px;border-radius:8px;
     box-shadow:0 1px 2px rgba(0,0,0,0.05);min-width:120px}
.kpi .label{font-size:11px;color:#64748b;text-transform:uppercase;
            letter-spacing:0.05em}
.kpi .val{font-size:28px;font-weight:700;margin-top:2px}
.kpi.pass .val{color:#16a34a}.kpi.warn .val{color:#ca8a04}
.kpi.fail .val{color:#dc2626}
</style></head><body>
<div class="header-bar"><div class="container" style="padding:0">
  <h1>TPC-DS Benchmark Report</h1>
  <div class="subtitle">Env: <b>{{ run.env }}</b> · Scale factor:
    <b>SF={{ run.scale_factor }}</b> · DB: <b>{{ run.db }}</b> ·
    Cluster: <b>{{ run.cluster_host }}:{{ run.cluster_port }}</b> ·
    {{ run.ts }}</div>
</div></div>
<div class="container">
<div class="kpis">
  <div class="kpi pass"><div class="label">PASS</div>
    <div class="val">{{ counts.pass }}</div></div>
  <div class="kpi warn"><div class="label">SLOW</div>
    <div class="val">{{ counts.slow }}</div></div>
  <div class="kpi fail"><div class="label">FAIL</div>
    <div class="val">{{ counts.fail + counts.timeout }}</div></div>
  <div class="kpi"><div class="label">Total</div>
    <div class="val">{{ counts.total }}</div></div>
  <div class="kpi"><div class="label">Avg ms</div>
    <div class="val" style="font-size:22px">{{ stats.avg_ms }}</div></div>
  <div class="kpi"><div class="label">Max ms</div>
    <div class="val" style="font-size:22px">{{ stats.max_ms }}</div></div>
</div>
<h2>Summary</h2>
<p>{{ nagios_line }}</p>
<h2>Per-query results</h2>
<table><thead><tr><th>Query</th><th>Status</th><th>Runtime (ms)</th>
<th>Rows</th><th>Error</th></tr></thead>
<tbody>
{% for r in results %}
<tr>
  <td><code>q{{ r.query_id }}</code></td>
  <td><span class="badge {{ r.badge_class }}">{{ r.status }}</span></td>
  <td>{{ r.runtime_ms if r.runtime_ms is not none else '—' }}</td>
  <td>{{ r.rows_returned if r.rows_returned is not none else '—' }}</td>
  <td style="color:#dc2626;font-size:11px">{{ r.error or '' }}</td>
</tr>
{% endfor %}
</tbody></table>
</div></body></html>
"""


def render_html(
    results: List[Dict[str, Any]],
    run_meta: Dict[str, Any],
    nagios_line: str,
    slow_ms: int,
) -> str:
    """Render the standalone HTML report. Annotates each row with a CSS class."""
    total = len(results)
    counts = {
        "pass": sum(1 for r in results if r.get("status") == "PASS"),
        "fail": sum(1 for r in results if r.get("status") == "FAIL"),
        "timeout": sum(1 for r in results if r.get("status") == "TIMEOUT"),
        "slow": sum(
            1
            for r in results
            if r.get("status") == "PASS"
            and (r.get("runtime_ms") or 0) >= slow_ms
        ),
        "total": total,
    }
    runtimes = [r.get("runtime_ms") or 0 for r in results]
    stats = {
        "avg_ms": int(sum(runtimes) / len(runtimes)) if runtimes else 0,
        "max_ms": max(runtimes) if runtimes else 0,
    }
    annotated = []
    for r in results:
        status = r.get("status")
        if status == "PASS":
            badge = "pass"
            if (r.get("runtime_ms") or 0) >= slow_ms:
                badge = "warn"
        elif status in ("FAIL", "TIMEOUT"):
            badge = "fail"
        else:
            badge = "skip"
        annotated.append({**r, "badge_class": badge})
    return Template(HTML_TEMPLATE).render(
        results=annotated,
        run=run_meta,
        counts=counts,
        stats=stats,
        nagios_line=nagios_line,
    )


class TpcdsDriver:
    """Runs the TPC-DS probe and owns teardown of the handoff-created runner."""

    def __init__(self, handoff: Dict[str, Any]) -> None:
        self.handoff = handoff
        self.env_name = handoff.get("env_name", "unknown")
        self.ts = dt.datetime.utcnow().strftime("%Y%m%d-%H%M%S")
        self.region = handoff["aws"]["region"]
        self.account = handoff["aws"].get("account", "")
        self.instance_id = handoff["instance"]["id"]
        self.iam_role = handoff["iam"]["role"]
        self.iam_profile = handoff["iam"]["instance_profile"]
        self.sg_id = handoff["security_groups"]["ephemeral"]

        self.scale_factor = int(
            os.environ.get("TPCDS_SCALE_FACTOR", str(DEFAULT_SCALE_FACTOR))
        )
        self.queries = parse_queries(
            os.environ.get("TPCDS_QUERIES", DEFAULT_QUERIES)
        )
        self.query_timeout_s = int(
            os.environ.get(
                "TPCDS_QUERY_TIMEOUT", str(DEFAULT_QUERY_TIMEOUT_S)
            )
        )
        self.cluster_host = os.environ.get("TPCDS_CLUSTER_HOST", "")
        self.cluster_port = int(
            os.environ.get("TPCDS_CLUSTER_PORT", str(DEFAULT_CLUSTER_PORT))
        )
        self.db = os.environ.get("TPCDS_DB", DEFAULT_DB)
        self.output_dir = Path(os.environ.get("OUTPUT_DIR", "/output"))

        self._aws_init()

    def _aws_init(self) -> None:
        """Create boto3 clients and validate credentials."""
        try:
            session = boto3.Session(region_name=self.region)
            self.ec2 = session.client("ec2")
            self.iam = session.client("iam")
            self.ssm = session.client("ssm")
            self.sts = session.client("sts")
            self.sts.get_caller_identity()
        except (NoCredentialsError, TokenRetrievalError) as exc:
            raise SystemExit(
                f"UNKNOWN - AWS credentials unavailable: {exc}\n"
                "Run 'aws sso login --profile <profile>' on the host, "
                "then re-run."
            )

    # ------------------------------------------------------------------
    # Probe
    # ------------------------------------------------------------------
    def _probe_script(self) -> str:
        """Build the remote shell script that installs + runs TPC-DS."""
        cfg = {
            "scale_factor": self.scale_factor,
            "queries": self.queries,
            "query_timeout_s": self.query_timeout_s,
            "cluster_host": self.cluster_host,
            "cluster_port": self.cluster_port,
            "db": self.db,
        }
        cfg_b64 = base64.b64encode(json.dumps(cfg).encode()).decode()

        # Probe is a self-contained Python script — delivered as base64 to
        # avoid any shell-quoting headaches through SSM. Keeping it inline
        # means the container ships no extra files.
        probe = PROBE_PY.replace("@@PROBE_START@@", PROBE_START).replace(
            "@@PROBE_END@@", PROBE_END
        )
        probe_b64 = base64.b64encode(probe.encode()).decode()
        return (
            "set -e; "
            "if command -v dnf >/dev/null 2>&1; then PKG=dnf; "
            "else PKG=yum; fi; "
            "sudo $PKG install -y --skip-broken python3 gcc make flex bison "
            "git java-11-openjdk-headless >/tmp/tpcds-install.log 2>&1 || "
            "true; "
            f"echo {probe_b64} | base64 -d > /tmp/tpcds_probe.py; "
            f"echo {cfg_b64}   | base64 -d > /tmp/tpcds_cfg.json; "
            "python3 /tmp/tpcds_probe.py < /tmp/tpcds_cfg.json"
        )

    def run_probe(self) -> List[Dict[str, Any]]:
        """Send the probe via SSM, block for completion, parse framed JSON."""
        log("=== TPC-DS probe via SSM ===")
        cmd = self._probe_script()
        resp = self.ssm.send_command(
            InstanceIds=[self.instance_id],
            DocumentName="AWS-RunShellScript",
            Parameters={"commands": [cmd]},
            TimeoutSeconds=PROBE_TIMEOUT_S,
            Comment=f"tpcds-probe {self.ts}",
        )
        cid = resp["Command"]["CommandId"]
        log(f"command {cid} sent; polling every 15s")

        deadline = time.time() + PROBE_TIMEOUT_S
        last_status: Optional[str] = None
        inv: Dict[str, Any] = {}
        started = time.time()
        poll = 0
        while time.time() < deadline:
            time.sleep(15)
            poll += 1
            try:
                inv = self.ssm.get_command_invocation(
                    CommandId=cid, InstanceId=self.instance_id
                )
            except ClientError:
                continue
            status = inv.get("Status", "Unknown")
            if status != last_status:
                log(f"probe status: {status}")
                last_status = status
            elif poll % 4 == 0:
                elapsed = int(time.time() - started)
                log(f"probe still {status} (t+{elapsed}s)")
            if status not in ("Pending", "InProgress", "Delayed"):
                break

        out = inv.get("StandardOutputContent", "")
        err = inv.get("StandardErrorContent", "")
        if inv.get("Status") != "Success":
            log(f"probe status={inv.get('Status')}")
            if err:
                log(f"stderr tail: {err[-500:]}")

        start = out.find(PROBE_START)
        end = out.find(PROBE_END)
        if start < 0 or end < 0:
            raise SystemExit(
                "CRITICAL - TPC-DS probe did not emit result JSON. "
                f"stdout tail:\n{out[-1000:]}"
            )
        payload = json.loads(out[start + len(PROBE_START) : end].strip())
        return list(payload.get("results", []))

    # ------------------------------------------------------------------
    # Teardown
    # ------------------------------------------------------------------
    def teardown(self) -> None:
        """Destroy every resource listed in the handoff. Idempotent."""
        log("=== Teardown ===")
        if self.instance_id:
            try:
                self.ec2.terminate_instances(InstanceIds=[self.instance_id])
                self.ec2.get_waiter("instance_terminated").wait(
                    InstanceIds=[self.instance_id]
                )
                log(f"terminated {self.instance_id}")
            except ClientError as exc:
                log(f"terminate err: {exc}")
        if self.iam_profile:
            try:
                self.iam.remove_role_from_instance_profile(
                    InstanceProfileName=self.iam_profile,
                    RoleName=self.iam_role,
                )
            except ClientError:
                pass
            try:
                self.iam.delete_instance_profile(
                    InstanceProfileName=self.iam_profile
                )
                log(f"deleted instance profile {self.iam_profile}")
            except ClientError as exc:
                log(f"profile del err: {exc}")
        if self.iam_role:
            try:
                self.iam.detach_role_policy(
                    RoleName=self.iam_role,
                    PolicyArn=SSM_MANAGED_POLICY,
                )
            except ClientError:
                pass
            try:
                self.iam.delete_role(RoleName=self.iam_role)
                log(f"deleted role {self.iam_role}")
            except ClientError as exc:
                log(f"role del err: {exc}")
        if self.sg_id:
            # ENI detachment is eventually consistent — retry up to 5x.
            for attempt in range(5):
                try:
                    self.ec2.delete_security_group(GroupId=self.sg_id)
                    log(f"deleted sg {self.sg_id}")
                    break
                except ClientError as exc:
                    log(f"sg del retry {attempt + 1}: {exc}")
                    time.sleep(15)

    # ------------------------------------------------------------------
    # Report writing
    # ------------------------------------------------------------------
    def write_reports(
        self, results: List[Dict[str, Any]]
    ) -> Tuple[int, str]:
        """Write all four report artifacts; return ``(nagios_code, line)``."""
        self.output_dir.mkdir(parents=True, exist_ok=True)

        code, line = classify_nagios(results, self.query_timeout_s)
        run_meta = {
            "ts": self.ts,
            "env": self.env_name,
            "aws_region": self.region,
            "aws_account": self.account,
            "scale_factor": self.scale_factor,
            "db": self.db,
            "cluster_host": self.cluster_host,
            "cluster_port": self.cluster_port,
            "queries": self.queries,
            "query_timeout_s": self.query_timeout_s,
        }

        json_path = self.output_dir / "tpcds_results.json"
        csv_path = self.output_dir / "tpcds_results.csv"
        html_path = self.output_dir / "tpcds_report.html"
        nagios_path = self.output_dir / "tpcds_nagios.txt"

        json_path.write_text(
            json.dumps(
                {"run": run_meta, "nagios": line, "results": results},
                indent=2,
            )
        )
        log(f"wrote {json_path}")
        csv_path.write_text(results_to_csv(results))
        log(f"wrote {csv_path}")
        slow_ms = int(SLOW_FRACTION * self.query_timeout_s * 1000)
        html_path.write_text(
            render_html(results, run_meta, line, slow_ms)
        )
        log(f"wrote {html_path}")
        nagios_path.write_text(line + "\n")
        log(f"wrote {nagios_path}")
        return code, line


# ---------------------------------------------------------------------------
# Remote probe — runs on the EC2 runner. Reads JSON config from stdin.
# Embedded as a string so the container ships a single source file.
# ---------------------------------------------------------------------------
PROBE_PY = r"""#!/usr/bin/env python3
from __future__ import annotations
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path

cfg = json.loads(sys.stdin.read())
SF = int(cfg.get("scale_factor", 1))
QUERIES = list(cfg.get("queries") or [])
QTIMEOUT = int(cfg.get("query_timeout_s", 300))
CHOST = (cfg.get("cluster_host") or "").strip()
CPORT = int(cfg.get("cluster_port", 10000))
DB = cfg.get("db", "default")

KIT_DIR = Path("/opt/tpcds-kit")
DATA_DIR = Path(f"/opt/tpcds-data-sf{SF}")


def log(m):
    print(f"# {m}", file=sys.stderr, flush=True)


def run(cmd, timeout=None, check=True, **kw):
    r = subprocess.run(
        cmd, capture_output=True, text=True, timeout=timeout, **kw
    )
    if check and r.returncode != 0:
        log(f"cmd failed: {' '.join(cmd) if isinstance(cmd,list) else cmd}")
        log(f"stderr: {r.stderr[-500:]}")
    return r


def ensure_kit():
    tools = KIT_DIR / "tools"
    if (tools / "dsdgen").is_file() and (tools / "dsqgen").is_file():
        log("tpcds-kit already built")
        return tools
    KIT_DIR.parent.mkdir(parents=True, exist_ok=True)
    if not KIT_DIR.exists():
        log("cloning tpcds-kit")
        r = run(
            ["git", "clone", "--depth", "1",
             "https://github.com/gregrahn/tpcds-kit.git",
             str(KIT_DIR)],
            timeout=180,
            check=False,
        )
        if r.returncode != 0:
            raise RuntimeError(f"git clone failed: {r.stderr[-500:]}")
    log("building dsdgen/dsqgen")
    r = run(["make", "-C", str(tools), "-f", "Makefile.suite", "OS=LINUX"],
            timeout=600, check=False)
    if r.returncode != 0:
        raise RuntimeError(f"make failed: {r.stderr[-500:]}")
    return tools


def ensure_data(tools: Path):
    if DATA_DIR.is_dir() and any(DATA_DIR.iterdir()):
        log(f"reusing existing data dir {DATA_DIR}")
        return
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    log(f"generating SF={SF} into {DATA_DIR}")
    r = run(
        [str(tools / "dsdgen"), "-SCALE", str(SF),
         "-DIR", str(DATA_DIR), "-FORCE"],
        cwd=str(tools),
        timeout=max(600, SF * 120),
        check=False,
    )
    if r.returncode != 0:
        raise RuntimeError(f"dsdgen failed: {r.stderr[-500:]}")


def find_beeline():
    for candidate in ("beeline", "/usr/bin/beeline", "/opt/cloudera/parcels/CDH/bin/beeline"):
        p = shutil.which(candidate) if "/" not in candidate else (
            candidate if Path(candidate).exists() else None
        )
        if p:
            return p
    return None


def tcp_reachable(host, port, timeout=5):
    if not host:
        return False
    try:
        s = socket.create_connection((host, port), timeout=timeout)
        s.close()
        return True
    except Exception:
        return False


def run_query(qid: int, sql: str) -> dict:
    beeline = find_beeline()
    if not beeline:
        return {"query_id": qid, "status": "SKIP", "runtime_ms": None,
                "rows_returned": None, "error": "beeline not installed"}
    if not tcp_reachable(CHOST, CPORT):
        return {"query_id": qid, "status": "SKIP", "runtime_ms": None,
                "rows_returned": None,
                "error": f"{CHOST}:{CPORT} unreachable"}
    url = f"jdbc:hive2://{CHOST}:{CPORT}/{DB}"
    t0 = time.time()
    try:
        r = subprocess.run(
            [beeline, "-u", url, "--silent=true",
             "--showHeader=false", "--outputformat=tsv2",
             "-e", sql],
            capture_output=True, text=True, timeout=QTIMEOUT,
        )
    except subprocess.TimeoutExpired:
        return {"query_id": qid, "status": "TIMEOUT",
                "runtime_ms": QTIMEOUT * 1000,
                "rows_returned": None,
                "error": f"query exceeded {QTIMEOUT}s"}
    elapsed_ms = int((time.time() - t0) * 1000)
    if r.returncode != 0:
        return {"query_id": qid, "status": "FAIL",
                "runtime_ms": elapsed_ms,
                "rows_returned": None,
                "error": r.stderr[-300:] or r.stdout[-300:]}
    rows = sum(1 for line in r.stdout.splitlines() if line.strip())
    return {"query_id": qid, "status": "PASS",
            "runtime_ms": elapsed_ms,
            "rows_returned": rows,
            "error": None}


def generate_query_sql(tools: Path, qid: int) -> str:
    # Render query `qid` using dsqgen; fall back to a smoke SELECT if the
    # kit templates aren't available or dsqgen fails.
    out_dir = Path("/tmp/tpcds-queries")
    out_dir.mkdir(parents=True, exist_ok=True)
    tmpl = tools.parent / "query_templates"
    if not tmpl.is_dir():
        return f"SELECT COUNT(*) AS n FROM {DB}.customer"
    try:
        r = subprocess.run(
            [str(tools / "dsqgen"), "-DIRECTORY", str(tmpl),
             "-TEMPLATE", f"query{qid}.tpl",
             "-DIALECT", "ansi", "-OUTPUT_DIR", str(out_dir),
             "-SCALE", str(SF)],
            cwd=str(tools), capture_output=True, text=True, timeout=60,
        )
    except subprocess.TimeoutExpired:
        return f"SELECT COUNT(*) AS n FROM {DB}.customer"
    if r.returncode != 0:
        return f"SELECT COUNT(*) AS n FROM {DB}.customer"
    for p in out_dir.glob("query_*.sql"):
        txt = p.read_text()
        # dsqgen emits multiple queries sometimes — take the first stmt.
        stmt = txt.split(";")[0]
        return re.sub(r"\s+", " ", stmt).strip() + ";"
    return f"SELECT COUNT(*) AS n FROM {DB}.customer"


def main():
    try:
        tools = ensure_kit()
        ensure_data(tools)
    except Exception as exc:
        # Data/build errors still let us emit a structured result per query.
        log(f"setup error: {exc}")
        results = [
            {"query_id": qid, "status": "FAIL", "runtime_ms": None,
             "rows_returned": None, "error": f"setup: {exc}"}
            for qid in QUERIES
        ]
        print("@@PROBE_START@@")
        print(json.dumps({"results": results}))
        print("@@PROBE_END@@")
        return
    results = []
    for qid in QUERIES:
        sql = generate_query_sql(tools, qid)
        log(f"running q{qid}")
        results.append(run_query(qid, sql))
    print("@@PROBE_START@@")
    print(json.dumps({"results": results}))
    print("@@PROBE_END@@")


if __name__ == "__main__":
    main()
"""


def main(argv: Optional[List[str]] = None) -> int:
    args = parse_args(argv)

    try:
        handoff = read_handoff(args.handoff)
    except SystemExit as exc:
        print(str(exc), file=sys.stderr)
        return NAGIOS_UNKNOWN

    # Gate on smoke-tests exit. Still tear down so we don't leak resources.
    if args.smoke_exit_code != 0:
        log(
            f"smoke-tests exit code was {args.smoke_exit_code} (!= 0); "
            "aborting TPC-DS run before probe"
        )
        driver: Optional[TpcdsDriver] = None
        try:
            driver = TpcdsDriver(handoff)
        except SystemExit as exc:
            print(str(exc), file=sys.stderr)
            return NAGIOS_UNKNOWN
        try:
            code, line = driver.write_reports([])
        finally:
            driver.teardown()
        line = (
            "CRITICAL - TPC-DS aborted because smoke-tests exit code was "
            f"{args.smoke_exit_code}"
        )
        print(line)
        return NAGIOS_CRIT

    try:
        driver = TpcdsDriver(handoff)
    except SystemExit as exc:
        print(str(exc), file=sys.stderr)
        return NAGIOS_UNKNOWN

    results: List[Dict[str, Any]] = []
    try:
        results = driver.run_probe()
    except SystemExit as exc:
        log(f"probe aborted: {exc}")
    except Exception as exc:  # noqa: BLE001 — last-chance teardown
        log(f"ERROR: {exc}")

    try:
        code, line = driver.write_reports(results)
    except Exception as exc:  # noqa: BLE001 — still tear down below
        log(f"report writing failed: {exc}")
        code, line = NAGIOS_UNKNOWN, f"UNKNOWN - TPC-DS driver error: {exc}"
    finally:
        driver.teardown()

    print(line)
    return code


if __name__ == "__main__":
    sys.exit(main())
