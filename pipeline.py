from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal, ROUND_HALF_UP
import hashlib
import json
import math
import os
import re
import sqlite3
import subprocess
import time
import uuid
from datetime import datetime
from pathlib import Path

from dotenv import load_dotenv
from google import genai
from google.genai import types

load_dotenv()

OUTPUT_ROOT = Path("generated_output")
OUTPUT_ROOT.mkdir(exist_ok=True)
DB_PATH = Path("audit_trail.db")
MODEL_CANDIDATES = ["gemini-3.8-flash", "gemini-3.6-flash", "gemini-3.5-flash-lite", "gemini-4-hydrogen"]


def init_db():
    conn = sqlite3.connect(DB_PATH)
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS modernization_runs (
            run_id TEXT PRIMARY KEY,
            created_at TEXT,
            filename TEXT,
            source_language TEXT,
            source_hash TEXT,
            model_used TEXT,
            rules_count INTEGER,
            tests_total INTEGER,
            tests_passed INTEGER,
            build_status TEXT,
            equivalence_status TEXT,
            healing_attempts INTEGER,
            artifact_dir TEXT,
            report_json TEXT
        )
        """
    )
    conn.commit()
    conn.close()


init_db()

_key_counter = 0

def get_client():
    raw = os.getenv("GEMINI_API_KEY", "").strip()
    keys = [k.strip() for k in raw.split(",") if k.strip() and k.strip() != "PASTE_YOUR_KEY_HERE"]
    if not keys:
        raise ValueError("Missing GEMINI_API_KEY in environment.")
    return [genai.Client(api_key=k) for k in keys]


def clean_json_text(text: str) -> str:
    text = text.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    return text.strip()


def call_llm_json(clients, prompt: str) -> tuple[dict, str]:
    global _key_counter
    if not isinstance(clients, list):
        clients = [clients]
    start = _key_counter % len(clients)
    _key_counter += 1
    ordered_clients = clients[start:] + clients[:start]

    last_error = None
    for client in ordered_clients:
        for model_name in MODEL_CANDIDATES:
            try:
                response = client.models.generate_content(
                    model=model_name,
                    contents=prompt,
                    config=types.GenerateContentConfig(
                        response_mime_type="application/json",
                        temperature=0.1,
                    ),
                )
                parsed = json.loads(clean_json_text(response.text), strict=False)
                return parsed, model_name
            except json.JSONDecodeError as exc:
                last_error = exc
                continue
            except Exception as exc:
                last_error = exc
                err_msg = str(exc).lower()
                if any(code in err_msg for code in [
                    "404", "not found", "429", "quota", "403",
                    "permission", "503", "unavailable", "overloaded", "500"
                ]):
                    continue
                raise
    raise RuntimeError(f"All Gemini keys/models failed. Last error: {last_error}")


def round2(val) -> float:
    return float(Decimal(str(float(val))).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def apply_deterministic_oracle(oracle_code: str, test_cases: list[dict]) -> bool:
    if not oracle_code or not test_cases:
        return False
    try:
        ns = {"math": math, "round2": round2}
        exec(oracle_code, ns)
        fn = ns.get("evaluate_legacy")
        if not callable(fn):
            return False
        updated = 0
        for tc in test_cases:
            computed = fn(dict(tc["input"]))
            if isinstance(computed, dict) and computed:
                tc["expected_output"] = computed
                updated += 1
        return updated == len(test_cases)
    except Exception:
        return False


def values_match(expected, actual) -> bool:
    if isinstance(expected, (int, float)) and isinstance(actual, (int, float)):
        return abs(round(float(expected), 2) - round(float(actual), 2)) <= 0.01
    if isinstance(expected, str) and isinstance(actual, str):
        return expected.strip().upper() == actual.strip().upper()
    return expected == actual


def norm_key(k: str) -> str:
    return re.sub(r"[^a-z0-9]", "", str(k).lower())


def compare_outputs(expected: dict, actual: dict) -> tuple[bool, list[str]]:
    diffs = []
    actual_norm = {norm_key(k): v for k, v in actual.items()}
    for key, exp_val in expected.items():
        nk = norm_key(key)
        if nk not in actual_norm:
            diffs.append(f"Missing field '{key}' (expected {exp_val})")
        elif not values_match(exp_val, actual_norm[nk]):
            diffs.append(f"Field '{key}': expected {exp_val}, got {actual_norm[nk]}")
    return len(diffs) == 0, diffs


def compile_go_service(run_dir: Path, go_code: str) -> tuple[bool, str, Path]:
    go_mod = "module modernized-service\n\ngo 1.21\n"
    (run_dir / "go.mod").write_text(go_mod, encoding="utf-8")
    (run_dir / "main.go").write_text(go_code, encoding="utf-8")

    bin_name = "modernized_app.exe" if os.name == "nt" else "modernized_app"
    bin_path = (run_dir / bin_name).resolve()

    proc = subprocess.run(
        ["go", "build", "-p", "1", "-o", str(bin_path), "main.go"],
        cwd=str(run_dir),
        capture_output=True,
        text=True,
        timeout=120,
    )
    if proc.returncode != 0:
        return False, (proc.stderr or proc.stdout).strip(), bin_path
    return True, "Build succeeded (0 errors, 0 warnings)", bin_path


def run_go_binary(bin_path: Path, payload: dict) -> tuple[bool, dict | str, float]:
    start = time.perf_counter()
    try:
        proc = subprocess.run(
            [str(bin_path), "--eval"],
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            timeout=10,
        )
        elapsed_ms = round((time.perf_counter() - start) * 1000, 2)
        if proc.returncode != 0:
            return False, (proc.stderr or proc.stdout or "Non-zero exit").strip(), elapsed_ms
        raw_out = proc.stdout.strip()
        for line in reversed(raw_out.splitlines()):
            line = line.strip()
            if line.startswith("{") and line.endswith("}"):
                return True, json.loads(line), elapsed_ms
        return True, json.loads(raw_out), elapsed_ms
    except Exception as exc:
        elapsed_ms = round((time.perf_counter() - start) * 1000, 2)
        return False, str(exc), elapsed_ms


def execute_test_suite(bin_path: Path, test_cases: list[dict]) -> list[dict]:
    results = []
    for tc in test_cases:
        ok, actual_or_err, elapsed_ms = run_go_binary(bin_path, tc["input"])
        if not ok:
            results.append(
                {
                    "test_id": tc["test_id"],
                    "name": tc["name"],
                    "category": tc.get("category", "Functional"),
                    "rule_ids": tc.get("rule_ids", []),
                    "input": tc["input"],
                    "expected_output": tc["expected_output"],
                    "actual_output": {"error": actual_or_err},
                    "passed": False,
                    "diffs": [f"Runtime error: {actual_or_err}"],
                    "latency_ms": elapsed_ms,
                }
            )
        else:
            passed, diffs = compare_outputs(tc["expected_output"], actual_or_err)
            results.append(
                {
                    "test_id": tc["test_id"],
                    "name": tc["name"],
                    "category": tc.get("category", "Functional"),
                    "rule_ids": tc.get("rule_ids", []),
                    "input": tc["input"],
                    "expected_output": tc["expected_output"],
                    "actual_output": actual_or_err,
                    "passed": passed,
                    "diffs": diffs,
                    "latency_ms": elapsed_ms,
                }
            )
    return results


def run_modernization_pipeline(source_code: str, filename: str, language: str) -> dict:
    client = get_client()
    run_id = f"RUN-{uuid.uuid4().hex[:8].upper()}"
    run_dir = OUTPUT_ROOT / run_id
    run_dir.mkdir(parents=True, exist_ok=True)

    source_hash = hashlib.sha256(source_code.encode("utf-8")).hexdigest()[:16]
    numbered_code = "\n".join(
        f"{idx + 1:03d}: {line}" for idx, line in enumerate(source_code.splitlines())
    )
    agent_logs = []

    # ------------------------------------------------------------------
    # AGENT 1: DISCOVERY & BUSINESS RULE EXTRACTION AGENT
    # ------------------------------------------------------------------
    discovery_prompt = f"""
You are an enterprise Legacy Code Discovery & Business Rule Extraction Agent.
Analyze the following {language} program ({filename}). Line numbers are prefixed as 001:, 002:, etc.

SOURCE CODE:
{numbered_code}

Return a strict JSON object with this exact schema:
{{
  "program_summary": "2-sentence executive summary of what this legacy program does",
  "modules": [
    {{"name": "paragraph or block name", "lines": "e.g. 30-47", "purpose": "short description"}}
  ],
  "dependencies": [
    {{
      "legacy_dependency": "e.g. ACCT-IN-FILE (ACCOUNTS.DAT sequential flat file)",
      "type": "File I/O | Database | External Call",
      "modern_replacement": "e.g. PostgreSQL/SQLite accounts table + REST API payload"
    }}
  ],
  "input_schema": [
    {{"field": "snake_case_name", "type": "string | number | integer", "legacy_var": "IN-ACCT-TYPE"}}
  ],
  "output_schema": [
    {{"field": "snake_case_name", "type": "string | number | integer", "legacy_var": "WS-FINAL-BALANCE"}}
  ],
  "business_rules": [
    {{
      "rule_id": "BR-001",
      "title": "Short rule title",
      "description": "Exact testable business logic including thresholds and rounding",
      "legacy_lines": "e.g. 31-38",
      "confidence": 0.98
    }}
  ],
  "risk_hotspots": ["list 2-3 specific migration risks like decimal precision, rounding, or negative inputs"]
}}
"""
    discovery, model_used = call_llm_json(client, discovery_prompt)
    agent_logs.append(
        {
            "agent": "Discovery & Business Rule Agent",
            "status": "COMPLETED",
            "detail": f"Extracted {len(discovery.get('business_rules', []))} business rules and {len(discovery.get('dependencies', []))} legacy dependencies.",
        }
    )

    # ------------------------------------------------------------------
    # AGENT 2 & AGENT 3 (RUN IN PARALLEL FOR SPEED)
    # ------------------------------------------------------------------
    transform_prompt = f"""
You are a Senior Legacy-to-Go Transformation & Cloud-Native Modernization Agent.
Convert the {language} program into idiomatic, production-clean Go code that STRICTLY preserves every calculation, rounding rule (round monetary/decimal outputs to 2 decimal places using math.Round(val*100)/100), and edge case.

SOURCE CODE:
{numbered_code}

EXTRACTED ANALYSIS:
{json.dumps(discovery, indent=2)}

STRICT REQUIREMENTS FOR main.go:
1. Package must be `package main`.
2. MUST use ONLY Go standard library packages (encoding/json, fmt, math, net/http, os, strings). ZERO external imports!
3. CRITICAL: Every field in `Input` and `Output` structs MUST start with an UPPERCASE letter (exported in Go!) and MUST have exact json tags matching `input_schema` and `output_schema`, e.g. `FinalBalance float64 \`json:"final_balance"\``.
4. Normalize incoming string fields with `strings.ToUpper(strings.TrimSpace(...))` before comparing.
5. Implement clean modular Go functions (one per logical capability) with inline comments like `// Implements BR-001`. Round all float/money outputs with `math.Round(val*100)/100`.
6. In `main()`:
   - Check `if len(os.Args) > 1 && os.Args[1] == "--eval"` FIRST (do NOT use the `flag` package).
   - Inside that `--eval` block: decode JSON from `os.Stdin` into `var in Input`, compute `out := processRecord(in)`, write ONLY `json.NewEncoder(os.Stdout).Encode(out)` (NO extra fmt.Println text!), and `return`.
   - Otherwise: start an HTTP server on `:8090` with `GET /health` and `POST /api/process`.

Return a strict JSON object with this exact schema:
{{
  "go_code": "complete compilable main.go source code",
  "sql_schema": "clean SQLite/PostgreSQL DDL CREATE TABLE statements modernizing legacy files/data",
  "dockerfile": "multi-stage production Dockerfile for the Go service",
  "ci_pipeline": "GitHub Actions YAML (.github/workflows/ci.yml) running go test, go build, and docker build",
  "traceability_links": [
    {{
      "rule_id": "BR-001",
      "legacy_lines": "31-38",
      "go_function": "calculateInterest",
      "notes": "Preserves tiered rates and 2-decimal rounding"
    }}
  ]
}}
"""

    test_prompt = f"""
You are a Differential Equivalence Test Generation Agent.
Analyze the legacy {language} program and produce:
1. `oracle_python`: A pure Python function `def evaluate_legacy(inp):` that faithfully executes the exact {language} formulas line-by-line (no imports needed; `round2(x)` and `math` are already preloaded). It must read keys matching `input_schema` (normalize strings with `.strip().upper()`), apply `round2(...)` to decimal/monetary results, and return a dict with the EXACT field names in `output_schema`.
2. `test_cases`: 8 thorough test cases covering Normal paths, Exact Threshold Boundaries, Zero values, and Negative/Edge cases, with `input` matching `input_schema` and `expected_output` matching `output_schema`.

SOURCE CODE:
{numbered_code}

INPUT SCHEMA: {json.dumps(discovery.get("input_schema", []))}
OUTPUT SCHEMA: {json.dumps(discovery.get("output_schema", []))}
BUSINESS RULES: {json.dumps(discovery.get("business_rules", []))}

Return a strict JSON object with this exact schema:
{{
  "oracle_python": "def evaluate_legacy(inp):\\n    ...",
  "test_cases": [
    {{
      "test_id": "TC-001",
      "name": "Short descriptive test name",
      "category": "Normal | Boundary | Edge Case",
      "rule_ids": ["BR-001"],
      "input": {{}},
      "expected_output": {{}}
    }}
  ]
}}
"""

    with ThreadPoolExecutor(max_workers=2) as pool:
        f_transform = pool.submit(call_llm_json, client, transform_prompt)
        f_tests = pool.submit(call_llm_json, client, test_prompt)
        transformed, _ = f_transform.result()
        test_suite_data, _ = f_tests.result()

    go_code = transformed["go_code"]
    test_cases = test_suite_data.get("test_cases", [])
    oracle_ok = apply_deterministic_oracle(test_suite_data.get("oracle_python", ""), test_cases)

    agent_logs.append(
        {
            "agent": "Transformation & Dependency Agent",
            "status": "COMPLETED",
            "detail": "Generated Go microservice, SQL schema migration, Dockerfile, and CI/CD pipeline (parallel execution).",
        }
    )
    agent_logs.append(
        {
            "agent": "Test Generation & Oracle Agent",
            "status": "COMPLETED",
            "detail": f"Generated {len(test_cases)} boundary test cases"
            + (" and computed exact expected outputs via deterministic reference oracle." if oracle_ok else "."),
        }
    )

    # ------------------------------------------------------------------
    # STAGE 4 & 5: REAL GO COMPILATION + DIFFERENTIAL VERIFICATION + SELF-HEALING LOOP
    # ------------------------------------------------------------------
    healing_attempts = 0
    max_heal = 2
    build_ok = False
    build_log = ""
    test_results = []
    bin_path = None

    while True:
        build_ok, build_log, bin_path = compile_go_service(run_dir, go_code)

        if build_ok:
            test_results = execute_test_suite(bin_path, test_cases)
            failed_tests = [t for t in test_results if not t["passed"]]
            if not failed_tests:
                agent_logs.append(
                    {
                        "agent": "Verification & Equivalence Gate",
                        "status": "PASSED",
                        "detail": f"Go binary compiled and passed {len(test_results)}/{len(test_results)} differential tests (100% equivalence).",
                    }
                )
                break
        else:
            failed_tests = []

        if healing_attempts >= max_heal:
            agent_logs.append(
                {
                    "agent": "Verification & Equivalence Gate",
                    "status": "NEEDS_REVIEW",
                    "detail": f"Completed after {healing_attempts} self-healing attempts. Build={build_ok}.",
                }
            )
            break

        healing_attempts += 1
        failure_context = (
            f"GO COMPILER ERROR:\n{build_log}"
            if not build_ok
            else f"FAILED DIFFERENTIAL TESTS:\n{json.dumps(failed_tests, indent=2)}"
        )
        heal_prompt = f"""
You are a Self-Healing Verification Agent. Fix the Go code so it compiles cleanly with Go standard library ONLY and passes 100% of equivalence tests against the legacy {language} program.

LEGACY SOURCE:
{numbered_code}

CURRENT main.go:
{go_code}

FAILURE REPORT:
{failure_context}

Return strict JSON: {{"go_code": "fixed complete main.go source code", "fix_summary": "1-sentence summary of what was fixed"}}
"""
        healed, _ = call_llm_json(client, heal_prompt)
        go_code = healed["go_code"]
        agent_logs.append(
            {
                "agent": f"Self-Healing Agent (Attempt #{healing_attempts})",
                "status": "HEALED",
                "detail": healed.get("fix_summary", "Patched Go implementation based on verification feedback."),
            }
        )

    # Save generated deployment & migration artifacts to disk
    (run_dir / "source_legacy.txt").write_text(source_code, encoding="utf-8")
    (run_dir / "schema.sql").write_text(transformed.get("sql_schema", ""), encoding="utf-8")
    (run_dir / "Dockerfile").write_text(transformed.get("dockerfile", ""), encoding="utf-8")
    workflows_dir = run_dir / ".github" / "workflows"
    workflows_dir.mkdir(parents=True, exist_ok=True)
    (workflows_dir / "ci.yml").write_text(transformed.get("ci_pipeline", ""), encoding="utf-8")

    # Build enriched bi-directional Traceability Matrix
    link_map = {item["rule_id"]: item for item in transformed.get("traceability_links", [])}
    traceability_matrix = []
    for rule in discovery.get("business_rules", []):
        rid = rule["rule_id"]
        link = link_map.get(rid, {})
        linked_tests = [
            {"test_id": t["test_id"], "passed": t["passed"]}
            for t in test_results
            if rid in t.get("rule_ids", [])
        ]
        traceability_matrix.append(
            {
                "rule_id": rid,
                "title": rule["title"],
                "description": rule["description"],
                "legacy_lines": link.get("legacy_lines") or rule.get("legacy_lines", "-"),
                "go_function": link.get("go_function", "processRecord"),
                "confidence": rule.get("confidence", 0.95),
                "linked_tests": linked_tests,
                "verified": bool(linked_tests) and all(t["passed"] for t in linked_tests),
            }
        )

    passed_count = sum(1 for t in test_results if t["passed"])
    total_count = len(test_results)
    equiv_status = "PASSED" if (build_ok and total_count > 0 and passed_count == total_count) else "REVIEW_REQUIRED"

    report = {
        "run_id": run_id,
        "created_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "filename": filename,
        "source_language": language,
        "source_hash": source_hash,
        "model_used": model_used,
        "artifact_dir": str(run_dir),
        "binary_path": str(bin_path) if bin_path else "",
        "build_ok": build_ok,
        "build_log": build_log,
        "equivalence_status": equiv_status,
        "tests_passed": passed_count,
        "tests_total": total_count,
        "pass_rate": round((passed_count / total_count) * 100, 1) if total_count else 0.0,
        "healing_attempts": healing_attempts,
        "agent_logs": agent_logs,
        "discovery": discovery,
        "go_code": go_code,
        "sql_schema": transformed.get("sql_schema", ""),
        "dockerfile": transformed.get("dockerfile", ""),
        "ci_pipeline": transformed.get("ci_pipeline", ""),
        "test_results": test_results,
        "traceability_matrix": traceability_matrix,
        "source_code": source_code,
    }

    (run_dir / "traceability_report.json").write_text(json.dumps(report, indent=2), encoding="utf-8")

    # Persist to SQLite Audit Database
    conn = sqlite3.connect(DB_PATH)
    conn.execute(
        """
        INSERT INTO modernization_runs VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            run_id,
            report["created_at"],
            filename,
            language,
            source_hash,
            model_used,
            len(traceability_matrix),
            total_count,
            passed_count,
            "PASS" if build_ok else "FAIL",
            equiv_status,
            healing_attempts,
            str(run_dir),
            json.dumps(report),
        ),
    )
    conn.commit()
    conn.close()

    return report


def get_audit_history() -> list[dict]:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        """
        SELECT run_id, created_at, filename, source_language, source_hash,
               model_used, rules_count, tests_total, tests_passed,
               build_status, equivalence_status, healing_attempts
        FROM modernization_runs
        ORDER BY created_at DESC
        LIMIT 10
        """
    ).fetchall()
    conn.close()
    return [dict(r) for r in rows]