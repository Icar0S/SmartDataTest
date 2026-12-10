"""Flask routes for Checklist Support QA."""

import io
import os
from datetime import datetime
from pathlib import Path

from flask import Blueprint, g, jsonify, request, send_file
from werkzeug.exceptions import HTTPException

from errors import internal_error
from limiter import limit_for, limiter
from ownership import current_owner

from .models import run_to_dict, template_to_dict
from .reports import generate_markdown_report, generate_pdf_report
from .storage import ChecklistStorage, load_template

# Create blueprint
checklist_bp = Blueprint("checklist", __name__, url_prefix="/api/checklist")

# Initialize storage.
#
# The path used to be hard-coded to <repo>/data/checklist, which in a container
# resolves to /app/data — outside the persistent volume, so every checklist run
# was silently lost on restart. It is configurable now so deployments can point
# it at durable storage; the default is unchanged for local development.
STORAGE_PATH = Path(
    os.getenv("CHECKLIST_STORAGE_PATH", str(Path(__file__).parent.parent.parent / "data" / "checklist"))
)
storage = ChecklistStorage(STORAGE_PATH)

# Load template once at startup
TEMPLATE = load_template()
ITEM_IDS = frozenset(item.id for dim in TEMPLATE.dimensions for item in dim.items)

# Bounds on what a client may store or have rendered into a report. Without
# them a run file, and each report, grew with whatever the request carried.
_MAX_MARKS = 500
_MAX_TEXT = 500
_MAX_RECOMMENDATIONS = 20
_MAX_RECOMMENDATION_TEXT = 4000
_MAX_SOURCES = 10
_METADATA_FIELDS = (
    "tester_name",
    "test_environment",
    "browser_platform",
    "test_duration",
    "additional_notes",
)


def _owned_run(run_id):
    """The run, if it belongs to the account making the request."""
    if not storage.owned_by(run_id, current_owner()):
        return None
    return storage.get_run(run_id)


def _validated_metadata(metadata):
    """Metadata as stored, or an error message."""
    if metadata is None:
        return None, None
    if not isinstance(metadata, dict):
        return None, "metadata must be an object"
    clean = {}
    for field in _METADATA_FIELDS:
        value = metadata.get(field)
        if value is None:
            continue
        if not isinstance(value, str) or len(value) > _MAX_TEXT:
            return None, f"metadata.{field} must be text of at most {_MAX_TEXT} characters"
        clean[field] = value
    return clean, None


def _validated_recommendations(recommendations):
    """Recommendations to render into a report, or an error message."""
    if recommendations is None:
        return [], None
    if not isinstance(recommendations, list) or len(recommendations) > _MAX_RECOMMENDATIONS:
        return None, f"recommendations must be a list of at most {_MAX_RECOMMENDATIONS} items"
    clean = []
    for rec in recommendations:
        if not isinstance(rec, dict):
            return None, "each recommendation must be an object"
        title, content = rec.get("title", ""), rec.get("content", "")
        sources = rec.get("sources", [])
        if not isinstance(title, str) or len(title) > _MAX_TEXT:
            return None, f"recommendation title must be text of at most {_MAX_TEXT} characters"
        if not isinstance(content, str) or len(content) > _MAX_RECOMMENDATION_TEXT:
            return None, (
                "recommendation content must be text of at most "
                f"{_MAX_RECOMMENDATION_TEXT} characters"
            )
        if (
            not isinstance(sources, list)
            or len(sources) > _MAX_SOURCES
            or not all(isinstance(src, str) and len(src) <= _MAX_TEXT for src in sources)
        ):
            return None, f"recommendation sources must be a list of at most {_MAX_SOURCES} texts"
        clean.append({"title": title, "content": content, "sources": sources})
    return clean, None


@checklist_bp.route("/health", methods=["GET"])
def health_check():
    """Health check endpoint."""
    return jsonify({"status": "ok", "message": "Checklist service is running"})


@checklist_bp.route("/template", methods=["GET"])
def get_template():
    """Get the checklist template.

    Returns:
        JSON with template data
    """
    return jsonify(template_to_dict(TEMPLATE))


@checklist_bp.route("/runs", methods=["POST"])
def create_run():
    """Create a new checklist run.

    Request JSON:
        user_id: User identifier. Ignored when a person is logged in: the run
            is then theirs, whatever the client says.
        project_id: Optional project identifier

    Returns:
        JSON with created run data
    """
    try:
        data = request.get_json()

        if not data:
            return jsonify({"error": "No data provided"}), 400

        person = g.get("user")
        user_id = person["email"] if person else data.get("user_id")
        if not user_id:
            return jsonify({"error": "user_id is required"}), 400

        project_id = data.get("project_id")

        if not isinstance(user_id, str) or len(user_id) > _MAX_TEXT:
            return jsonify({"error": "user_id must be text"}), 400
        if project_id is not None and (not isinstance(project_id, str) or len(project_id) > _MAX_TEXT):
            return jsonify({"error": "project_id must be text"}), 400

        # Create run
        run = storage.create_run(user_id, project_id, owner=current_owner())

        return (
            jsonify(
                {
                    "id": run.id,
                    "user_id": run.user_id,
                    "project_id": run.project_id,
                    "created_at": run.created_at.isoformat(),
                    "updated_at": run.updated_at.isoformat(),
                    "marks": {},
                }
            ),
            201,
        )

    except Exception as e:  # pylint: disable=broad-exception-caught
        return internal_error(e, "checklist.create")


@checklist_bp.route("/runs/<run_id>", methods=["GET"])
def get_run(run_id):
    """Get a checklist run by ID.

    Args:
        run_id: Run identifier

    Returns:
        JSON with run data
    """
    run = _owned_run(run_id)

    if not run:
        return jsonify({"error": "Run not found"}), 404

    return jsonify(run_to_dict(run))


@checklist_bp.route("/runs/<run_id>", methods=["PUT"])
def update_run(run_id):
    """Update marks and metadata for a checklist run.

    Args:
        run_id: Run identifier

    Request JSON:
        marks: List of {itemId, status} objects
        metadata: Optional object with test metadata fields

    Returns:
        JSON with updated run data
    """
    try:
        if not storage.owned_by(run_id, current_owner()):
            return jsonify({"error": "Run not found"}), 404

        data = request.get_json(silent=True)

        if not data or not isinstance(data, dict):
            return jsonify({"error": "No data provided"}), 400

        marks_list = data.get("marks", [])
        if not isinstance(marks_list, list) or len(marks_list) > _MAX_MARKS:
            return jsonify({"error": f"marks must be a list of at most {_MAX_MARKS} items"}), 400

        # Convert list to dict
        marks_dict = {}
        for mark in marks_list:
            if not isinstance(mark, dict):
                return jsonify({"error": "each mark must be an object"}), 400
            item_id = mark.get("itemId")
            status = mark.get("status")

            if not item_id or not status:
                continue

            # Only items of the template: anything else was stored as well
            # and pushed the coverage past 100%.
            if item_id not in ITEM_IDS:
                return jsonify({"error": f"Unknown item: {str(item_id)[:80]}"}), 400

            # Validate status
            if status not in ["DONE", "NOT_DONE"]:
                return jsonify({"error": f"Invalid status: {status}"}), 400

            marks_dict[item_id] = status

        # Get metadata if provided
        metadata_data, problem = _validated_metadata(data.get("metadata"))
        if problem:
            return jsonify({"error": problem}), 400

        # Update run
        run = storage.update_run(run_id, marks_dict, metadata_data)

        if not run:
            return jsonify({"error": "Run not found"}), 404

        return jsonify(run_to_dict(run))

    except Exception as e:  # pylint: disable=broad-exception-caught
        return internal_error(e, "checklist.update")


_rag_system = None


def _get_rag_system():
    """Return a lazily-built, process-wide SimpleRAG instance.

    Building a SimpleRAG parses the whole document store (tens of documents,
    thousands of chunks) into memory. Doing that per request — as this route
    used to — made every recommendation call re-read and re-chunk the entire
    knowledge base, which is the most expensive thing an unauthenticated
    caller could trigger. Build it once and reuse it.
    """
    global _rag_system  # pylint: disable=global-statement
    if _rag_system is None:
        from rag.config_simple import RAGConfig
        from rag.simple_rag import SimpleRAG

        _rag_system = SimpleRAG(RAGConfig.from_env())
    return _rag_system


@checklist_bp.route("/runs/<run_id>/recommendations", methods=["POST"])
@limiter.limit(limit_for("HEAVY"))
def generate_recommendations(run_id):
    """Generate recommendations using RAG for missing items.

    Args:
        run_id: Run identifier

    Request JSON:
        missingItemIds: List of item IDs that are not done

    Returns:
        JSON with recommendations
    """
    try:
        run = _owned_run(run_id)

        if not run:
            return jsonify({"error": "Run not found"}), 404

        data = request.get_json(silent=True)
        missing_item_ids = data.get("missingItemIds", []) if isinstance(data, dict) else []
        if not isinstance(missing_item_ids, list) or len(missing_item_ids) > _MAX_MARKS:
            return jsonify({"error": "missingItemIds must be a list of item ids"}), 400
        missing_item_ids = {item_id for item_id in missing_item_ids if isinstance(item_id, str)}

        # Find missing items
        missing_items = []
        for dim in TEMPLATE.dimensions:
            for item in dim.items:
                if item.id in missing_item_ids:
                    missing_items.append(item)

        # Sort by priority
        missing_items.sort(key=lambda x: x.priority_weight, reverse=True)

        # Build query for RAG
        if missing_items:
            query_parts = []
            for item in missing_items[:5]:  # Top 5 missing items
                query_parts.append(f"{item.code}: {item.title}")

            query = (
                "Forneça recomendações para implementar os seguintes itens de QA de Big Data:\n"
                + "\n".join(query_parts)
            )

            # Call RAG system (import here to avoid circular dependency)
            try:
                results = _get_rag_system().search(query, top_k=5)

                # Format recommendations
                recommendations = []

                # Add main recommendation based on missing items
                rec_content = f"Baseado nos itens faltantes priorizados, recomendamos focar em:\n\n"
                for i, item in enumerate(missing_items[:3], 1):
                    rec_content += f"{i}. **{item.code}**: {item.manual}\n"

                recommendations.append(
                    {
                        "title": "Prioridades Principais",
                        "content": rec_content,
                        "sources": [
                            r.get("metadata", {}).get("filename", "Unknown") for r in results[:3]
                        ],
                    }
                )

                # Add RAG-based recommendations
                for result in results[:3]:
                    recommendations.append(
                        {
                            "title": f"Recomendação: {result.get('metadata', {}).get('filename', 'Unknown')}",
                            # SimpleRAG.search returns the passage as "text";
                            # reading "content" left every card empty.
                            "content": result.get("text", "")[:500] + "...",
                            "sources": [result.get("metadata", {}).get("filename", "Unknown")],
                        }
                    )

                return jsonify({"recommendations": recommendations})

            except Exception as rag_error:
                # Fallback if RAG is not available
                print(f"RAG error: {rag_error}")

                recommendations = []
                for item in missing_items[:5]:
                    recommendations.append(
                        {
                            "title": f"{item.code} - {item.title}",
                            "content": item.manual,
                            "sources": item.references,
                        }
                    )

                return jsonify({"recommendations": recommendations})

        return jsonify({"recommendations": []})

    except Exception as e:  # pylint: disable=broad-exception-caught
        return internal_error(e, "checklist.recommendations")


@checklist_bp.route("/runs/<run_id>/report", methods=["POST"])
@limiter.limit(limit_for("HEAVY"))
def download_report(run_id):
    """Download report in PDF or Markdown format.

    Args:
        run_id: Run identifier

    Request JSON:
        format: "pdf" or "md"
        recommendations: Optional list of recommendations

    Returns:
        File download
    """
    try:
        run = _owned_run(run_id)

        if not run:
            return jsonify({"error": "Run not found"}), 404

        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            data = {}
        format_type = data.get("format", "pdf")
        recommendations, problem = _validated_recommendations(data.get("recommendations", []))
        if problem:
            return jsonify({"error": problem}), 400

        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")

        if format_type == "md":
            # Generate Markdown
            md_content = generate_markdown_report(run, TEMPLATE, recommendations)

            # Built in memory: each request used to leave a file in
            # reports/ that nothing ever removed.
            filename = f"checklist_report_{run_id[:8]}_{timestamp}.md"

            return send_file(
                io.BytesIO(md_content.encode("utf-8")),
                as_attachment=True,
                download_name=filename,
                mimetype="text/markdown",
            )

        elif format_type == "pdf":
            # Generate PDF
            pdf_buffer = generate_pdf_report(run, TEMPLATE, recommendations)

            filename = f"checklist_report_{run_id[:8]}_{timestamp}.pdf"

            return send_file(
                pdf_buffer,
                as_attachment=True,
                download_name=filename,
                mimetype="application/pdf",
            )

        else:
            return jsonify({"error": "Invalid format. Use 'pdf' or 'md'"}), 400

    except Exception as e:  # pylint: disable=broad-exception-caught
        return internal_error(e, "checklist.report")
