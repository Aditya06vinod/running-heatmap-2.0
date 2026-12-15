"""Minimal Flask web app for generating Strava GPS heatmaps from uploaded .zip exports."""

import tempfile
import uuid
import zipfile
from pathlib import Path

from flask import Flask, Response, jsonify, render_template, request, send_file

from heatmap_engine import generate_heatmap

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 500 * 1024 * 1024  # 500 MB

RESULTS_DIR = Path(__file__).parent / "outputs" / "web_results"
RESULTS_DIR.mkdir(parents=True, exist_ok=True)


def _safe_extract_zip(zip_path: Path, dest_dir: Path) -> Path:
    """Extract zip safely (zip-slip protected) and return directory containing activities.csv."""
    dest_resolved = dest_dir.resolve()
    with zipfile.ZipFile(zip_path, "r") as zf:
        for member in zf.infolist():
            target = (dest_dir / member.filename).resolve()
            if not str(target).startswith(str(dest_resolved)):
                raise ValueError("Invalid archive path.")
        zf.extractall(dest_dir)

    if (dest_dir / "activities.csv").exists():
        return dest_dir
    for csv_file in dest_dir.rglob("activities.csv"):
        return csv_file.parent
    raise ValueError("activities.csv not found inside the uploaded .zip file.")


@app.get("/")
def index():
    return render_template("index.html")


@app.post("/generate")
def generate():
    upload = request.files.get("file")
    if not upload or not upload.filename:
        return jsonify({"error": "Please select a .zip file."}), 400
    if not upload.filename.lower().endswith(".zip"):
        return jsonify({"error": "Only .zip files are supported."}), 400

    types = request.form.getlist("types") or ["Run", "Walk", "Ride"]
    date_from = request.form.get("date_from") or None
    date_to = request.form.get("date_to") or None
    try:
        radius_km = float(request.form.get("radius_km", "15") or 15)
    except ValueError:
        radius_km = 15.0

    try:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            zip_path = tmp_path / "upload.zip"
            upload.save(zip_path)
            export_dir = _safe_extract_zip(zip_path, tmp_path / "extracted")
            html_str, stats = generate_heatmap(
                activities_dir=export_dir,
                activity_types=types,
                date_from=date_from,
                date_to=date_to,
                radius_km=radius_km,
            )
    except zipfile.BadZipFile:
        return jsonify({"error": "Corrupted or invalid .zip file."}), 400
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    except Exception as e:
        return jsonify({"error": f"Processing failed: {e}"}), 500

    result_id = uuid.uuid4().hex[:12]
    out_file = RESULTS_DIR / f"{result_id}.html"
    out_file.write_text(html_str, encoding="utf-8")

    return jsonify({
        "id": result_id,
        "stats": stats,
        "view_url": f"/result/{result_id}",
        "download_url": f"/download/{result_id}",
    })


@app.get("/result/<result_id>")
def view_result(result_id: str):
    if not result_id.isalnum():
        return "Invalid ID", 400
    out_file = RESULTS_DIR / f"{result_id}.html"
    if not out_file.exists():
        return "Result not found", 404
    return Response(out_file.read_text(encoding="utf-8"), mimetype="text/html")


@app.get("/download/<result_id>")
def download_result(result_id: str):
    if not result_id.isalnum():
        return "Invalid ID", 400
    out_file = RESULTS_DIR / f"{result_id}.html"
    if not out_file.exists():
        return "Result not found", 404
    return send_file(out_file, as_attachment=True, download_name="heatmap.html")


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=5000, debug=False)
