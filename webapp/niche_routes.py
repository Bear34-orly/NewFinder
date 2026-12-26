"""
Routes for the Niches / Groups page (PostgreSQL read + Admin CRUD actions).
"""

import os
import time
from datetime import date, timedelta

from flask import Blueprint, jsonify, request

from config import niche_settings as cfg
from discovery.database import (
    get_connection,
    get_niche_clustering_meta,
    list_niche_clusters,
    list_niche_months,
    set_niche_cluster_hidden,
)

bp = Blueprint("niches", __name__, url_prefix="/api/niches")

_CACHE_SECONDS = 25
_cache: dict[tuple, dict] = {}


def default_month(today: date | None = None) -> str:
    """Return 'YYYY-MM': current month if day >= 10, otherwise previous month."""
    d = today or date.today()
    if d.day < 10:
        d = d.replace(day=1) - timedelta(days=1)
    return d.strftime("%Y-%m")


def _is_admin() -> bool:
    expected_key = (os.getenv("ADMIN_KEY") or "").strip()
    expected_token = (os.getenv("ADMIN_TOKEN") or "").strip()
    provided = (
        request.headers.get("X-Admin-Key")
        or request.headers.get("X-Admin-Token")
        or ""
    ).strip()
    if not provided:
        return False
    if expected_key and provided == expected_key:
        return True
    if expected_token and provided == expected_token:
        return True
    return False


def _invalidate_cache() -> None:
    _cache.clear()


def _get_cached_clusters(mode: str, month: str | None, include_hidden: bool) -> list[dict]:
    key = (mode, month or "all", bool(include_hidden))
    now = time.time()
    hit = _cache.get(key)
    if hit and now - hit["time"] <= _CACHE_SECONDS:
        return hit["data"]
    data = list_niche_clusters(
        mode=mode,
        include_isolated=True,
        month=month,
        include_hidden=include_hidden,
    )
    _cache[key] = {"data": data, "time": now}
    return data


@bp.route("/meta")
def niches_meta():
    meta = get_niche_clustering_meta()
    mode_info = {}
    for key, mcfg in cfg.CLUSTERING_MODES.items():
        row = (meta.get("modes") or {}).get(key) or {}
        mode_info[key] = {
            "label": mcfg["label"],
            "description": mcfg["description"],
            "group_count": row.get("group_count", 0),
            "grouped_channels": row.get("grouped_channels", 0),
            "isolated_channels": row.get("isolated_channels", 0),
            "updated_at": row.get("updated_at"),
            "window_days": row.get("window_days") or cfg.WINDOW_DAYS,
            "status_filter": row.get("status_filter") or cfg.STATUS_FILTER,
        }
    active_mode = (request.args.get("mode") or "format_only").strip()
    if active_mode not in cfg.CLUSTERING_MODES:
        active_mode = "format_only"

    return jsonify({
        "modes": mode_info,
        "languages": list(cfg.LANGUAGES),
        "default_month": default_month(),
        "available_months": list_niche_months(active_mode),
        "cache": meta.get("cache") or {},
    })


@bp.route("")
def niches_list():
    mode = (request.args.get("mode") or "format_only").strip()
    if mode not in cfg.CLUSTERING_MODES:
        return jsonify({"error": f"Unknown mode: {mode}"}), 400

    month_param = (request.args.get("month") or "").strip().lower()
    if not month_param:
        month = default_month()
    elif month_param == "all":
        month = None
    else:
        month = month_param

    include_hidden = (request.args.get("include_hidden") or "0").strip() == "1" and _is_admin()
    search = (request.args.get("search") or "").strip().lower()
    active_lang = (request.args.get("active_lang") or "").strip().lower()
    sort_by = (request.args.get("sort") or "score").strip().lower()
    include_isolated = (request.args.get("include_isolated") or "0").strip() == "1"
    try:
        min_size = max(1, int(request.args.get("min_size") or 2))
    except ValueError:
        min_size = 2

    clusters = list(_get_cached_clusters(mode, month, include_hidden))
    out = []
    for cl in clusters:
        if cl.get("is_isolated"):
            if not include_isolated:
                continue
            if search:
                members = [
                    m for m in (cl.get("members") or [])
                    if search in (m.get("channel_title") or "").lower()
                    or search in (m.get("best_video_title") or "").lower()
                ]
                if not members:
                    continue
                cl = {**cl, "members": members, "channel_count": len(members)}
            out.append(cl)
            continue

        if (cl.get("channel_count") or 0) < min_size:
            continue
        if active_lang and active_lang != "all":
            if active_lang not in {k.lower() for k in (cl.get("active_languages") or {})}:
                continue
        if search:
            hay = " ".join([
                cl.get("name") or "",
                cl.get("niche_label") or "",
                cl.get("format_label") or "",
                cl.get("summary") or "",
                " ".join(m.get("channel_title") or "" for m in (cl.get("members") or [])),
            ]).lower()
            if search not in hay:
                continue
        out.append(cl)

    if sort_by == "size":
        out.sort(key=lambda c: c.get("channel_count") or 0, reverse=True)
    elif sort_by == "score":
        out.sort(key=lambda c: c.get("opportunity_score") or 0, reverse=True)
    elif sort_by == "langs":
        out.sort(key=lambda c: len(c.get("active_languages") or {}), reverse=True)

    return jsonify({
        "mode": mode,
        "month": month or "all",
        "default_month": default_month(),
        "clusters": out,
    })


@bp.route("/admin/<cluster_id>/hide", methods=["POST"])
def admin_hide_niche(cluster_id: str):
    if not _is_admin():
        return jsonify({"error": "Admin access denied"}), 403
    body = request.get_json(silent=True) or {}
    mode = (body.get("mode") or "format_only").strip()
    ok = set_niche_cluster_hidden(cluster_id, mode, True)
    _invalidate_cache()
    return jsonify({"ok": ok, "cluster_id": cluster_id, "is_hidden": True})


@bp.route("/admin/<cluster_id>/restore", methods=["POST"])
def admin_restore_niche(cluster_id: str):
    if not _is_admin():
        return jsonify({"error": "Admin access denied"}), 403
    body = request.get_json(silent=True) or {}
    mode = (body.get("mode") or "format_only").strip()
    ok = set_niche_cluster_hidden(cluster_id, mode, False)
    _invalidate_cache()
    return jsonify({"ok": ok, "cluster_id": cluster_id, "is_hidden": False})


@bp.route("/admin/<cluster_id>", methods=["DELETE"])
def admin_delete_niche(cluster_id: str):
    if not _is_admin():
        return jsonify({"error": "Admin access denied"}), 403
    mode = (request.args.get("mode") or (request.get_json(silent=True) or {}).get("mode") or "format_only").strip()
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "DELETE FROM niche_cluster_members WHERE mode = %s AND cluster_id = %s",
                (mode, cluster_id),
            )
            cur.execute(
                "DELETE FROM niche_clusters WHERE mode = %s AND cluster_id = %s",
                (mode, cluster_id),
            )
            deleted = cur.rowcount > 0
        conn.commit()
    _invalidate_cache()
    if not deleted:
        return jsonify({"error": "Niche not found"}), 404
    return jsonify({"ok": True, "deleted": True, "cluster_id": cluster_id})


@bp.route("/admin/<cluster_id>/channels/<channel_id>", methods=["DELETE"])
def admin_remove_channel_from_niche(cluster_id: str, channel_id: str):
    if not _is_admin():
        return jsonify({"error": "Admin access denied"}), 403
    mode = (request.args.get("mode") or (request.get_json(silent=True) or {}).get("mode") or "format_only").strip()
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "DELETE FROM niche_cluster_members WHERE mode = %s AND cluster_id = %s AND channel_id = %s",
                (mode, cluster_id, channel_id),
            )
            removed = cur.rowcount > 0
            if removed:
                cur.execute(
                    """
                    UPDATE niche_clusters
                    SET channel_count = (
                        SELECT COUNT(*) FROM niche_cluster_members
                        WHERE mode = %s AND cluster_id = %s
                    )
                    WHERE mode = %s AND cluster_id = %s
                    """,
                    (mode, cluster_id, mode, cluster_id),
                )
        conn.commit()
    _invalidate_cache()
    if not removed:
        return jsonify({"error": "Channel not found in this niche"}), 404
    return jsonify({"ok": True, "removed": True, "cluster_id": cluster_id, "channel_id": channel_id})
