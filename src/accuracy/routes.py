"""Flask routes for Data Accuracy feature."""

import json
import math
import uuid
from pathlib import Path

import pandas as pd
from flask import Blueprint, jsonify, request, send_file
from werkzeug.exceptions import HTTPException
from werkzeug.utils import secure_filename

from errors import internal_error
from limiter import limit_for, limiter
from ownership import claim, new_session_id, owned_session_dir, purge_expired
from spreadsheet_safety import neutralize_formulas

from .config import AccuracyConfig
from .processor import (
    DatasetTooLarge,
    compare_and_correct,
    normalize_column_name,
    read_dataset,
)

# Create blueprint
accuracy_bp = Blueprint("accuracy", __name__, url_prefix="/api/accuracy")

# Initialize config
config = AccuracyConfig.from_env()

# Ensure storage directories exist
config.storage_path.mkdir(parents=True, exist_ok=True)
(config.storage_path / "uploads").mkdir(exist_ok=True)
(config.storage_path / "results").mkdir(exist_ok=True)


@accuracy_bp.route("/health", methods=["GET"])
def health_check():
    """Health check endpoint."""
    return jsonify({"status": "ok", "message": "Data Accuracy service is running"})


@accuracy_bp.route("/upload", methods=["POST"])
@limiter.limit(limit_for("UPLOAD"))
def upload_dataset():
    """Handle dataset upload.

    Query params:
        role: 'gold' or 'target'

    Returns:
        JSON with sessionId, role, datasetId, columns, and preview
    """
    try:
        # Get role from query params
        role = request.args.get("role")
        if role not in ["gold", "target"]:
            return jsonify({"error": "Role must be 'gold' or 'target'"}), 400

        # Check file in request
        if "file" not in request.files:
            return jsonify({"error": "No file provided"}), 400

        file = request.files["file"]
        if file.filename == "" or file.filename is None:
            return jsonify({"error": "No file selected"}), 400

        # Check file extension
        file_ext = Path(file.filename).suffix.lower()
        if file_ext not in config.allowed_file_types:
            return (
                jsonify(
                    {
                        "error": f"File type {file_ext} not allowed. Allowed types: {config.allowed_file_types}"
                    }
                ),
                400,
            )

        # Check file size
        file.seek(0, 2)  # Seek to end
        file_size = file.tell()
        file.seek(0)  # Reset to beginning

        max_size = config.max_upload_mb * 1024 * 1024
        if file_size > max_size:
            return (
                jsonify(
                    {
                        "error": f"File size ({file_size / 1024 / 1024:.2f}MB) exceeds maximum ({config.max_upload_mb}MB)"
                    }
                ),
                400,
            )

        # The second upload of a comparison joins the session the first one
        # opened. Only a session that exists and belongs to this account can be
        # joined: the id is never turned into a new directory as received.
        uploads = config.storage_path / "uploads"
        session_id = request.args.get("sessionId")
        if session_id:
            session_dir = owned_session_dir(uploads, session_id)
            if session_dir is None:
                return jsonify({"error": "Session not found"}), 404
        else:
            session_id = new_session_id()
            session_dir = uploads / session_id
            claim(session_dir)
            purge_expired(config.storage_path / "results")

        file_path = session_dir / f"{role}{file_ext}"
        # A file left by an earlier attempt with another extension would be
        # picked up by compare-correct instead of this one.
        for stale in session_dir.glob(f"{role}.*"):
            stale.unlink()
        file.save(file_path)

        # Read dataset
        try:
            df = read_dataset(file_path, max_rows=config.max_rows)
        except DatasetTooLarge as exc:
            file_path.unlink(missing_ok=True)
            return jsonify({"error": str(exc)}), 400

        # Normalize column names
        original_columns = df.columns.tolist()
        df.columns = [normalize_column_name(col) for col in df.columns]

        # Get columns and preview
        columns = df.columns.tolist()
        preview = df.head(20).to_dict(orient="records")

        # Convert any NaN values to None for JSON serialization
        for record in preview:
            for key, value in record.items():
                if pd.isna(value):
                    record[key] = None

        dataset_id = str(uuid.uuid4())

        return jsonify(
            {
                "sessionId": session_id,
                "role": role,
                "datasetId": dataset_id,
                "columns": columns,
                "originalColumns": original_columns,
                "preview": preview,
                "rowCount": len(df),
            }
        )

    except Exception as e:  # pylint: disable=broad-exception-caught
        return internal_error(e, "accuracy.upload")


def _validated_options(options):
    """The comparison options, or an error message.

    tolerance and decimalPlaces reach numpy and round() as given. A negative or
    NaN tolerance made every value count as a mismatch, the most expensive path
    through the comparison.
    """
    if not isinstance(options, dict):
        return None, "options must be an object"
    tolerance = options.get("tolerance", 0.0)
    if isinstance(tolerance, bool) or not isinstance(tolerance, (int, float)):
        return None, "tolerance must be a number"
    if not math.isfinite(tolerance) or tolerance < 0:
        return None, "tolerance must be a finite number >= 0"
    decimal_places = options.get("decimalPlaces", 2)
    if isinstance(decimal_places, bool) or not isinstance(decimal_places, int):
        return None, "decimalPlaces must be an integer"
    if not 0 <= decimal_places <= 10:
        return None, "decimalPlaces must be between 0 and 10"
    return options, None


_MAX_COLUMNS = 500


def _column_list(value, name):
    if (
        not isinstance(value, list)
        or not value
        or len(value) > _MAX_COLUMNS
        or not all(isinstance(col, str) and 0 < len(col) <= 200 for col in value)
    ):
        return f"{name} must be a non-empty list of column names"
    return None


@accuracy_bp.route("/compare-correct", methods=["POST"])
@limiter.limit(limit_for("HEAVY"))
def compare_correct():
    """Compare and correct datasets.

    Body JSON:
        {
            "sessionId": "string",
            "goldDatasetId": "string",
            "targetDatasetId": "string",
            "keyColumns": ["col1", "col2"],
            "valueColumns": ["val1", "val2"],
            "options": {
                "normalizeKeys": true,
                "lowercase": true,
                "stripAccents": true,
                "stripPunctuation": true,
                "coerceNumeric": true,
                "decimalPlaces": 2,
                "tolerance": 0.0,
                "targetDuplicatePolicy": "keep_last"
            }
        }

    Returns:
        JSON with summary, diffSample, and download links
    """
    try:
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            return jsonify({"error": "JSON body required"}), 400

        # Validate required fields
        required_fields = ["sessionId", "keyColumns", "valueColumns"]
        for field in required_fields:
            if field not in data:
                return jsonify({"error": f"Missing required field: {field}"}), 400

        session_id = data["sessionId"]
        key_columns = data["keyColumns"]
        value_columns = data["valueColumns"]
        for value, name in ((key_columns, "keyColumns"), (value_columns, "valueColumns")):
            problem = _column_list(value, name)
            if problem:
                return jsonify({"error": problem}), 400
        options, problem = _validated_options(data.get("options", {}))
        if problem:
            return jsonify({"error": problem}), 400

        # Find uploaded files
        session_dir = owned_session_dir(config.storage_path / "uploads", session_id)
        if session_dir is None:
            return jsonify({"error": "Session not found"}), 404

        # Find gold and target files
        gold_file = None
        target_file = None

        for file_path in session_dir.iterdir():
            if file_path.stem == "gold":
                gold_file = file_path
            elif file_path.stem == "target":
                target_file = file_path

        if not gold_file or not target_file:
            return (
                jsonify({"error": "Both GOLD and TARGET datasets must be uploaded"}),
                400,
            )

        # Read datasets
        gold_df = read_dataset(gold_file, max_rows=config.max_rows)
        target_df = read_dataset(target_file, max_rows=config.max_rows)

        # Compare and correct
        corrected_df, summary, differences = compare_and_correct(
            gold_df, target_df, key_columns, value_columns, options
        )

        # Save results
        results_dir = config.storage_path / "results" / session_id
        results_dir.mkdir(parents=True, exist_ok=True)

        # Save corrected dataset
        corrected_path = results_dir / "target_corrected.csv"
        neutralize_formulas(corrected_df).to_csv(corrected_path, index=False)

        # Save diff CSV
        if differences:
            diff_df = pd.DataFrame(differences)
            # Flatten keys dict into columns
            if "keys" in diff_df.columns:
                keys_df = pd.json_normalize(diff_df["keys"].tolist())
                diff_df = pd.concat([keys_df, diff_df.drop("keys", axis=1)], axis=1)

            diff_path = results_dir / "diff.csv"
            neutralize_formulas(diff_df).to_csv(diff_path, index=False)
        else:
            # Create empty diff file
            diff_path = results_dir / "diff.csv"
            pd.DataFrame(columns=["message"]).to_csv(diff_path, index=False)

        # Save report JSON
        report = {
            "summary": summary,
            "parameters": {
                "keyColumns": key_columns,
                "valueColumns": value_columns,
                "options": options,
            },
            "differences": differences[:100],  # Limit to first 100 for JSON
        }

        report_path = results_dir / "report.json"
        with open(report_path, "w") as f:
            json.dump(report, f, indent=2)

        # Return response
        return jsonify(
            {
                "summary": summary,
                "diffSample": differences[:50],  # First 50 for response
                "download": {
                    "correctedCsv": f"/api/accuracy/download/{session_id}/target_corrected.csv",
                    "diffCsv": f"/api/accuracy/download/{session_id}/diff.csv",
                    "reportJson": f"/api/accuracy/download/{session_id}/report.json",
                },
            }
        )

    except ValueError as e:
        # Raised by the comparison for problems with the request itself, such
        # as a key column that is not in the file; the text names the column.
        return jsonify({"error": str(e)}), 422
    except Exception as e:  # pylint: disable=broad-exception-caught
        return internal_error(e, "accuracy.compare")


@accuracy_bp.route("/download/<session_id>/<filename>", methods=["GET"])
def download_file(session_id, filename):
    """Download generated file.

    Args:
        session_id: Session ID
        filename: Name of file to download

    Returns:
        File download
    """
    try:
        # Sanitize filename to prevent path traversal
        filename = secure_filename(filename)

        # Only allow specific files
        allowed_files = ["target_corrected.csv", "diff.csv", "report.json"]
        if filename not in allowed_files:
            return jsonify({"error": "File not allowed"}), 403

        if owned_session_dir(config.storage_path / "uploads", session_id) is None:
            return jsonify({"error": "File not found"}), 404
        file_path = config.storage_path / "results" / session_id / filename

        if not file_path.exists():
            return jsonify({"error": "File not found"}), 404

        # Determine mimetype based on file extension
        if filename.endswith(".csv"):
            mimetype = "text/csv"
        elif filename.endswith(".json"):
            mimetype = "application/json"
        else:
            mimetype = "application/octet-stream"

        return send_file(file_path, as_attachment=True, download_name=filename, mimetype=mimetype)

    except Exception as e:  # pylint: disable=broad-exception-caught
        return internal_error(e, "accuracy.download")
