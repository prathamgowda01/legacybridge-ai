from pathlib import Path
from flask import Flask, jsonify, render_template, request

from pipeline import get_audit_history, run_go_binary, run_modernization_pipeline
from samples import SAMPLES

app = Flask(__name__)


@app.route("/")
def index():
    return render_template("index.html")


@app.route("/api/samples", methods=["GET"])
def list_samples():
    return jsonify(SAMPLES)


@app.route("/api/modernize", methods=["POST"])
def modernize():
    data = request.get_json(force=True)
    source_code = (data.get("source_code") or "").strip()
    filename = (data.get("filename") or "LEGACY.cbl").strip()
    language = (data.get("language") or "COBOL").strip().upper()

    if not source_code:
        return jsonify({"error": "Please provide legacy COBOL or FORTRAN source code."}), 400

    try:
        report = run_modernization_pipeline(source_code, filename, language)
        return jsonify(report)
    except Exception as exc:
        return jsonify({"error": str(exc)}), 500


@app.route("/api/test-live", methods=["POST"])
def test_live_binary():
    data = request.get_json(force=True)
    binary_path = data.get("binary_path", "")
    payload = data.get("payload")

    if not binary_path or not Path(binary_path).exists():
        return jsonify({"error": "Compiled Go binary not found. Run modernization first."}), 400
    if not isinstance(payload, dict):
        return jsonify({"error": "Payload must be a valid JSON object."}), 400

    ok, output, latency_ms = run_go_binary(Path(binary_path), payload)
    if not ok:
        return jsonify({"ok": False, "error": output, "latency_ms": latency_ms}), 500
    return jsonify({"ok": True, "output": output, "latency_ms": latency_ms})


@app.route("/api/audit", methods=["GET"])
def audit():
    return jsonify(get_audit_history())


if __name__ == "__main__":
    app.run(debug=True, port=5000)