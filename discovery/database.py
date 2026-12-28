"""
Stockage des chaînes validées dans PostgreSQL (Supabase).
L'adresse de connexion est lue dans DATABASE_URL (fichier .env en local,
variable d'environnement sur Render).

Les fonctions utilisées par le site (lecture, suppression) réutilisent des
connexions déjà ouvertes (pool) pour éviter la latence d'une nouvelle
connexion à chaque clic.
"""

import json
import os
from contextlib import contextmanager
from datetime import datetime, timezone

import psycopg2
import psycopg2.extras
from psycopg2.extras import execute_values
from psycopg2 import pool
from dotenv import load_dotenv

load_dotenv(override=True)

DATABASE_URL = (os.environ.get("DATABASE_URL") or "").replace(":5432/", ":5432/").replace(":5432?", ":5432?")

_initialized = False
_pool = None


def get_connection():
    """Connexion directe (utilisée par les scripts ponctuels)."""
    if not DATABASE_URL:
        raise RuntimeError("DATABASE_URL manquant (fichier .env ou variable d'environnement).")
    return psycopg2.connect(DATABASE_URL, connect_timeout=15)


def _get_pool():
    global _pool
    if _pool is None:
        if not DATABASE_URL:
            raise RuntimeError("DATABASE_URL manquant (fichier .env ou variable d'environnement).")
        _pool = pool.ThreadedConnectionPool(1, 15, DATABASE_URL, connect_timeout=30, keepalives=1, keepalives_idle=30, keepalives_interval=10, keepalives_count=5)
    return _pool


@contextmanager
def pooled_connection():
    """Emprunte une connexion du pool et la rend à la fin."""
    p = _get_pool()
    conn = p.getconn()
    broken = False
    try:
        yield conn
    except psycopg2.OperationalError:
        broken = True
        raise
    finally:
        if broken or conn.closed:
            p.putconn(conn, close=True)
        else:
            try:
                conn.rollback()
            except Exception:
                pass
            p.putconn(conn)


_INIT_DONE = False

def init_db():
    return
    global _initialized
    if _initialized:
        return
    conn = get_connection()
    with conn.cursor() as cur:
        cur.execute("""
            CREATE TABLE IF NOT EXISTS channels (
                channel_id TEXT PRIMARY KEY,
                channel_title TEXT,
                channel_url TEXT,
                channel_thumbnail_url TEXT,
                channel_banner_url TEXT,
                channel_description TEXT,
                recent_video_ids TEXT,
                channel_status TEXT,
                market TEXT,
                subscriber_count BIGINT,
                video_count INTEGER,
                strong_video_count INTEGER,
                proven_video_count INTEGER,
                total_videos_checked INTEGER,
                density_score DOUBLE PRECISION,
                view_sub_ratio DOUBLE PRECISION,
                detected_language TEXT,
                best_video_title TEXT,
                best_video_id TEXT,
                first_discovered_at TEXT,
                last_checked_at TEXT
            )
        """)
        # Requête de recherche qui a trouvé la chaîne (pour juger les mots-clés)
        def _missing_cols(table_name: str, expected: list[str]) -> list[str]:
            cur.execute(
                "SELECT column_name FROM information_schema.columns WHERE table_name = %s",
                (table_name,),
            )
            existing = {r[0] for r in cur.fetchall()}
            return [c for c in expected if c not in existing]

        if "query_source" in _missing_cols("channels", ["query_source"]):
            cur.execute("ALTER TABLE channels ADD COLUMN IF NOT EXISTS query_source TEXT")

        # Chaînes supprimées par l'utilisateur : refus définitif + exemples négatifs
        cur.execute("""
            CREATE TABLE IF NOT EXISTS rejected_channels (
                channel_id TEXT PRIMARY KEY,
                channel_title TEXT,
                market TEXT,
                detected_language TEXT,
                best_video_title TEXT,
                query_source TEXT,
                rejected_at TEXT,
                reject_reason TEXT
            )
        """)
        # Raison du refus : 'face' (a un visage), 'topic' (sujet sans intérêt), 'unknown'
        if "reject_reason" in _missing_cols("rejected_channels", ["reject_reason"]):
            cur.execute("ALTER TABLE rejected_channels ADD COLUMN IF NOT EXISTS reject_reason TEXT")

        # Indices "visage" (filtre faceless v2) : part des miniatures avec un grand visage,
        # part des miniatures montrant la même personne, part des titres avec un signal de texte.
        for table in ("channels", "rejected_channels"):
            missing = _missing_cols(table, ["face_ratio", "same_face_ratio", "face_text_ratio", "face_checked_at"])
            for col, col_type in (
                ("face_ratio", "DOUBLE PRECISION"),
                ("same_face_ratio", "DOUBLE PRECISION"),
                ("face_text_ratio", "DOUBLE PRECISION"),
                ("face_checked_at", "TEXT"),
            ):
                if col in missing:
                    cur.execute(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS {col} {col_type}")

        # Titres des vidéos fortes (matière première de l'apprentissage des mots-clés)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS video_titles (
                video_id TEXT PRIMARY KEY,
                channel_id TEXT,
                market TEXT,
                language TEXT,
                title TEXT,
                views BIGINT,
                recorded_at TEXT
            )
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS idx_video_titles_channel ON video_titles (channel_id)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_video_titles_market_lang ON video_titles (market, language)")

        # Carte du radar : une ligne par "case" (langue + catégorie + durée + tranche de dates).
        # Ancienne version (sans colonne language) : on la supprime, ce n'est qu'une carte de progression,
        # le radar la reconstruit tout seul.
        cur.execute("SELECT to_regclass('radar_cells') IS NOT NULL")
        if cur.fetchone()[0]:
            cur.execute("SELECT 1 FROM information_schema.columns "
                        "WHERE table_name = 'radar_cells' AND column_name = 'language'")
            if cur.fetchone() is None:
                cur.execute("DROP TABLE radar_cells")
        cur.execute("""
            CREATE TABLE IF NOT EXISTS radar_cells (
                language TEXT NOT NULL,
                category TEXT NOT NULL,
                duration TEXT NOT NULL,
                slice_start TEXT NOT NULL,
                slice_end TEXT NOT NULL,
                state TEXT NOT NULL DEFAULT 'open',
                pages_done INTEGER NOT NULL DEFAULT 0,
                page_token TEXT,
                videos_seen INTEGER NOT NULL DEFAULT 0,
                videos_qualifying INTEGER NOT NULL DEFAULT 0,
                created_at TEXT,
                finished_at TEXT,
                last_run_at TEXT,
                PRIMARY KEY (language, category, duration, slice_start, slice_end)
            )
        """)

        # Cache des empreintes vectorielles (Couche 1) et profils Vision JSON (Couche 2)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS channel_embeddings (
                channel_id TEXT PRIMARY KEY,
                content_hash TEXT,
                text_model TEXT,
                vision_embed_model TEXT,
                title_vec TEXT,
                thumb_vec TEXT,
                titles_used INTEGER,
                thumbs_used INTEGER,
                embedded_at TEXT,
                vision_profile TEXT,
                vision_niche_vec TEXT,
                vision_format_vec TEXT,
                vision_model TEXT,
                vision_hash TEXT,
                vision_checked_at TEXT
            )
        """)

        # Groupes / niches calculés (Couche 3), un jeu par mode (niche_format, format_only, niche_only)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS niche_clusters (
                cluster_id TEXT NOT NULL,
                mode TEXT NOT NULL,
                name TEXT,
                niche_label TEXT,
                format_label TEXT,
                summary TEXT,
                title_formula TEXT,
                thumbnail_style TEXT,
                active_languages TEXT,
                missing_languages TEXT,
                opportunity_score DOUBLE PRECISION,
                channel_count INTEGER,
                proven_count INTEGER,
                total_strong_views BIGINT,
                median_subscribers BIGINT,
                avg_density DOUBLE PRECISION,
                named_by TEXT,
                is_isolated BOOLEAN NOT NULL DEFAULT FALSE,
                window_days INTEGER,
                status_filter TEXT,
                updated_at TEXT,
                PRIMARY KEY (mode, cluster_id)
            )
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS idx_niche_clusters_mode ON niche_clusters (mode)")

        cur.execute("""
            CREATE TABLE IF NOT EXISTS niche_cluster_members (
                mode TEXT NOT NULL,
                cluster_id TEXT NOT NULL,
                channel_id TEXT NOT NULL,
                similarity_to_center DOUBLE PRECISION,
                is_outlier_hint BOOLEAN NOT NULL DEFAULT FALSE,
                outlier_reason TEXT,
                PRIMARY KEY (mode, channel_id)
            )
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS idx_niche_members_cluster ON niche_cluster_members (mode, cluster_id)")
    conn.commit()
    conn.close()
    _initialized = True


def save_validated_channels(channels: list[dict], market: str):
    init_db()
    conn = get_connection()
    now = datetime.now(timezone.utc).isoformat()
    month_key = now[:7]

    with conn.cursor() as cur:
        cur.execute("SELECT channel_id FROM rejected_channels")
        rejected = {r[0] for r in cur.fetchall()}
        skipped = 0
        saved = 0

        for c in channels:
            if c["channel_id"] in rejected:
                skipped += 1
                continue
            saved += 1
            recent_ids = json.dumps(c.get("recent_thumbnail_ids", []))

            cur.execute("""
                INSERT INTO channels (
                    channel_id, channel_title, channel_url, channel_thumbnail_url,
                    channel_banner_url, channel_description, recent_video_ids,
                    channel_status, market, subscriber_count, video_count,
                    strong_video_count, proven_video_count, total_videos_checked,
                    density_score, view_sub_ratio, detected_language,
                    best_video_title, best_video_id, first_discovered_at,
                    last_checked_at, query_source,
                    face_ratio, same_face_ratio, face_text_ratio, face_checked_at
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                          %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (channel_id) DO UPDATE SET
                    face_ratio = COALESCE(EXCLUDED.face_ratio, channels.face_ratio),
                    same_face_ratio = COALESCE(EXCLUDED.same_face_ratio, channels.same_face_ratio),
                    face_text_ratio = COALESCE(EXCLUDED.face_text_ratio, channels.face_text_ratio),
                    face_checked_at = COALESCE(EXCLUDED.face_checked_at, channels.face_checked_at),
                    subscriber_count = EXCLUDED.subscriber_count,
                    video_count = EXCLUDED.video_count,
                    strong_video_count = EXCLUDED.strong_video_count,
                    proven_video_count = EXCLUDED.proven_video_count,
                    total_videos_checked = EXCLUDED.total_videos_checked,
                    density_score = EXCLUDED.density_score,
                    view_sub_ratio = EXCLUDED.view_sub_ratio,
                    channel_thumbnail_url = EXCLUDED.channel_thumbnail_url,
                    channel_banner_url = EXCLUDED.channel_banner_url,
                    channel_description = EXCLUDED.channel_description,
                    recent_video_ids = EXCLUDED.recent_video_ids,
                    channel_status = EXCLUDED.channel_status,
                    last_checked_at = EXCLUDED.last_checked_at,
                    query_source = COALESCE(channels.query_source, EXCLUDED.query_source)
            """, (
                c["channel_id"], c["channel_title"], c["channel_url"],
                c.get("channel_thumbnail_url"), c.get("channel_banner_url"),
                c.get("channel_description"), recent_ids,
                c.get("channel_status", "WATCHLIST"),
                market, c.get("subscriber_count"), c.get("video_count"),
                c.get("strong_video_count"), c.get("proven_video_count", 0),
                c.get("total_videos_checked"),
                c.get("density_score"), c.get("view_sub_ratio"),
                c.get("detected_language"), c.get("title"), c.get("video_id"),
                now, now, c.get("query_source"),
                c.get("face_ratio"), c.get("same_face_ratio"),
                c.get("face_text_ratio"), c.get("face_checked_at"),
            ))

            _insert_titles(cur, c["channel_id"], market, c.get("detected_language"),
                           (c.get("strong_videos") or []) + (c.get("proven_videos") or []), now)

    conn.commit()
    conn.close()
    msg = f"\n{saved} chaînes enregistrées dans la base PostgreSQL."
    if skipped:
        msg += f" ({skipped} ignorée(s) car refusées.)"
    print(msg)


def _insert_titles(cur, channel_id, market, language, videos, now):
    """Enregistre (ou met à jour) les titres de vidéos fortes d'une chaîne."""
    seen = set()
    for v in videos:
        vid, title = v.get("video_id"), v.get("title")
        if not vid or not title or vid in seen:
            continue
        seen.add(vid)
        cur.execute("""
            INSERT INTO video_titles (video_id, channel_id, market, language, title, views, recorded_at)
            VALUES (%s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (video_id) DO UPDATE SET
                views = EXCLUDED.views, title = EXCLUDED.title, recorded_at = EXCLUDED.recorded_at
        """, (vid, channel_id, market, language, title, v.get("view_count"), now))


def save_video_titles(channel_id: str, market: str, language: str, videos: list) -> int:
    """Utilisée par refresh.py : enregistre les titres de vidéos fortes d'une chaîne."""
    init_db()
    now = datetime.now(timezone.utc).isoformat()
    with pooled_connection() as conn:
        with conn.cursor() as cur:
            _insert_titles(cur, channel_id, market, language, videos, now)
        conn.commit()
    return len({v.get("video_id") for v in videos if v.get("video_id") and v.get("title")})


def list_rejected_ids() -> set:
    """Identifiants des chaînes supprimées par l'utilisateur (refus définitif)."""
    init_db()
    with pooled_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT channel_id FROM rejected_channels")
            return {r[0] for r in cur.fetchall()}


def list_all_channels() -> list[dict]:
    init_db()
    with pooled_connection() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute("SELECT * FROM channels ORDER BY density_score DESC NULLS LAST")
            rows = cur.fetchall()

    result = []
    for r in rows:
        d = dict(r)
        try:
            d["recent_video_ids"] = json.loads(d.get("recent_video_ids") or "[]")
        except (json.JSONDecodeError, TypeError):
            d["recent_video_ids"] = []
        result.append(d)
    return result


def delete_channel(channel_id: str, reason: str = "unknown") -> bool:
    """
    Supprime la chaîne ET la note comme refusée : elle ne reviendra plus jamais.
    reason : 'face' (la chaîne a un visage), 'topic' (sujet sans intérêt) ou 'unknown'.
    """
    if reason not in ("face", "topic"):
        reason = "unknown"
    init_db()
    with pooled_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                INSERT INTO rejected_channels (channel_id, channel_title, market, detected_language,
                                               best_video_title, query_source, rejected_at, reject_reason,
                                               face_ratio, same_face_ratio, face_text_ratio, face_checked_at)
                SELECT channel_id, channel_title, market, detected_language,
                       best_video_title, query_source, %s, %s,
                       face_ratio, same_face_ratio, face_text_ratio, face_checked_at
                FROM channels WHERE channel_id = %s
                ON CONFLICT (channel_id) DO NOTHING
            """, (datetime.now(timezone.utc).isoformat(), reason, channel_id))
            cur.execute("DELETE FROM channels WHERE channel_id = %s", (channel_id,))
            deleted = cur.rowcount > 0
        conn.commit()
    return deleted


def list_channel_refs(market: str | None = None) -> list[dict]:
    """Liste légère des chaînes (id, titre, marché, abonnés) pour le rafraîchissement."""
    init_db()
    with pooled_connection() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            if market:
                cur.execute("SELECT channel_id, channel_title, market, detected_language, subscriber_count "
                            "FROM channels WHERE market = %s ORDER BY last_checked_at ASC NULLS FIRST", (market,))
            else:
                cur.execute("SELECT channel_id, channel_title, market, detected_language, subscriber_count "
                            "FROM channels ORDER BY last_checked_at ASC NULLS FIRST")
            return [dict(r) for r in cur.fetchall()]


def update_channel_stats(channel_id: str, stats: dict) -> bool:
    """
    Met à jour uniquement les chiffres d'une chaîne déjà enregistrée.
    N'efface rien et ne change ni le marché, ni la date de découverte, ni le titre de la meilleure vidéo.
    """
    init_db()
    recent_ids = json.dumps(stats.get("recent_thumbnail_ids", []))
    now = datetime.now(timezone.utc).isoformat()
    with pooled_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                UPDATE channels SET
                    subscriber_count = %s,
                    video_count = %s,
                    strong_video_count = %s,
                    proven_video_count = %s,
                    total_videos_checked = %s,
                    density_score = %s,
                    channel_status = %s,
                    recent_video_ids = %s,
                    last_checked_at = %s
                WHERE channel_id = %s
            """, (
                stats.get("subscriber_count"), stats.get("video_count"),
                stats.get("strong_video_count"), stats.get("proven_video_count"),
                stats.get("total_videos_checked"), stats.get("density_score"),
                stats.get("channel_status"), recent_ids, now, channel_id,
            ))
            updated = cur.rowcount > 0
        conn.commit()
    return updated


def list_channels_for_face_scan(refresh: bool = False, market: str | None = None,
                                max_videos: int = 6) -> list[dict]:
    """
    Chaînes à analyser pour les visages : par défaut celles jamais analysées.
    Pour chaque chaîne : ses vidéos les plus vues (table video_titles), sinon ses
    vidéos récentes, et tous ses titres (pour le score de texte).
    Retourne [{channel_id, channel_title, language, titles, video_ids}].
    """
    init_db()
    with pooled_connection() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            sql = ("SELECT channel_id, channel_title, detected_language, best_video_title, "
                   "recent_video_ids FROM channels WHERE TRUE")
            params = []
            if not refresh:
                sql += " AND face_checked_at IS NULL"
            if market:
                sql += " AND market = %s"
                params.append(market)
            cur.execute(sql, params)
            rows = [dict(r) for r in cur.fetchall()]
            if not rows:
                return []

            ids = [r["channel_id"] for r in rows]
            cur.execute("""
                SELECT channel_id, video_id, title FROM (
                    SELECT channel_id, video_id, title,
                           ROW_NUMBER() OVER (PARTITION BY channel_id ORDER BY views DESC NULLS LAST) AS rn
                    FROM video_titles WHERE channel_id = ANY(%s)
                ) t ORDER BY channel_id, rn
            """, (ids,))
            top, titles = {}, {}
            for r in cur.fetchall():
                titles.setdefault(r["channel_id"], []).append(r["title"])
                if len(top.setdefault(r["channel_id"], [])) < max_videos:
                    top[r["channel_id"]].append(r["video_id"])

    result = []
    for r in rows:
        vids = top.get(r["channel_id"])
        if not vids:
            try:
                vids = json.loads(r.get("recent_video_ids") or "[]")
            except (json.JSONDecodeError, TypeError):
                vids = []
        all_titles = list(titles.get(r["channel_id"], []))
        if r.get("best_video_title"):
            all_titles.append(r["best_video_title"])
        result.append({"channel_id": r["channel_id"], "channel_title": r["channel_title"] or r["channel_id"],
                       "language": r.get("detected_language"), "titles": all_titles,
                       "video_ids": (vids or [])[:max_videos]})
    return result


def update_face_scores(channel_id: str, face_ratio: float | None = None,
                       same_face_ratio: float | None = None,
                       text_ratio: float | None = None) -> bool:
    """
    Enregistre les indices "visage" d'une chaîne déjà enregistrée (ne touche à rien d'autre).
    Les valeurs absentes (None) ne modifient rien. Les indices de miniatures
    (face_ratio, same_face_ratio) posent aussi la date d'analyse.
    """
    init_db()
    sets, params = [], []
    if face_ratio is not None and same_face_ratio is not None:
        sets += ["face_ratio = %s", "same_face_ratio = %s", "face_checked_at = %s"]
        params += [face_ratio, same_face_ratio, datetime.now(timezone.utc).isoformat()]
    if text_ratio is not None:
        sets.append("face_text_ratio = %s")
        params.append(text_ratio)
    if not sets:
        return False
    params.append(channel_id)
    with pooled_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(f"UPDATE channels SET {', '.join(sets)} WHERE channel_id = %s", params)
            updated = cur.rowcount > 0
        conn.commit()
    return updated


# ---------------------------------------------------------------------------
# Chaînes déjà connues
# ---------------------------------------------------------------------------

def existing_channel_ids(channel_ids: list[str]) -> set:
    """Parmi ces identifiants, ceux qui sont DÉJÀ dans la table channels."""
    if not channel_ids:
        return set()
    init_db()
    with pooled_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT channel_id FROM channels WHERE channel_id = ANY(%s)", (list(channel_ids),))
            return {r[0] for r in cur.fetchall()}


# ---------------------------------------------------------------------------
# Radar : carte des cases explorées
# ---------------------------------------------------------------------------

_CELL_COLS = ("language", "category", "duration", "slice_start", "slice_end", "state", "pages_done", "page_token",
              "videos_seen", "videos_qualifying", "created_at", "finished_at", "last_run_at")


def radar_load_cells(language: str) -> list[dict]:
    init_db()
    with pooled_connection() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute("SELECT " + ", ".join(_CELL_COLS) + " FROM radar_cells WHERE language = %s", (language,))
            return [dict(r) for r in cur.fetchall()]


def radar_save_cell(cell: dict) -> None:
    """Crée ou met à jour une case (clé : language, category, duration, slice_start, slice_end)."""
    init_db()
    now = datetime.now(timezone.utc).isoformat()
    values = {
        "language": cell["language"], "category": cell["category"], "duration": cell["duration"],
        "slice_start": cell["slice_start"], "slice_end": cell["slice_end"],
        "state": cell.get("state", "open"), "pages_done": cell.get("pages_done", 0),
        "page_token": cell.get("page_token"), "videos_seen": cell.get("videos_seen", 0),
        "videos_qualifying": cell.get("videos_qualifying", 0),
        "created_at": cell.get("created_at") or now, "finished_at": cell.get("finished_at"),
        "last_run_at": cell.get("last_run_at"),
    }
    cols = list(values.keys())
    key = ("language", "category", "duration", "slice_start", "slice_end")
    updates = ", ".join(f"{c} = EXCLUDED.{c}" for c in cols if c not in key + ("created_at",))
    with pooled_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO radar_cells (" + ", ".join(cols) + ") VALUES (" + ", ".join(["%s"] * len(cols)) + ") "
                "ON CONFLICT (" + ", ".join(key) + ") DO UPDATE SET " + updates,
                [values[c] for c in cols])
        conn.commit()


# ---------------------------------------------------------------------------
# Regroupement multi-langues des niches (Couches 1, 2 et 3)
# ---------------------------------------------------------------------------

def list_channels_for_clustering(days: int | None = 30, status: str | None = "PROVEN",
                                 lang: str | None = None,
                                 max_titles: int = 10, max_videos: int = 6) -> list[dict]:
    """
    Charge les chaînes cibles pour le clustering avec leurs meilleurs titres et vidéos
    (triés par vues décroissantes depuis video_titles, avec repli sur recent_video_ids).
    """
    init_db()
    with pooled_connection() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute("SELECT * FROM channels")
            rows = [dict(r) for r in cur.fetchall()]
            if status and status.upper() != "ALL":
                statuses = {s.strip().upper() for s in status.split(",") if s.strip()}
                if statuses:
                    rows = [r for r in rows if (r.get("channel_status") or "").strip().upper() in statuses]
            if lang and lang.lower() != "all":
                langs = {l.strip().lower() for l in lang.split(",") if l.strip()}
                if langs:
                    rows = [r for r in rows if (r.get("detected_language") or "").strip().lower() in langs]
            rows.sort(key=lambda r: str(r.get("first_discovered_at") or ""), reverse=True)

            if days is not None and days > 0:
                from datetime import timedelta
                cutoff = datetime.now(timezone.utc) - timedelta(days=days)
                kept = []
                for r in rows:
                    raw = r.get("first_discovered_at")
                    if not raw:
                        continue
                    try:
                        dt = datetime.fromisoformat(raw)
                        if dt.tzinfo is None:
                            dt = dt.replace(tzinfo=timezone.utc)
                        if dt >= cutoff:
                            kept.append(r)
                    except ValueError:
                        continue
                rows = kept

            if not rows:
                return []

            ids = [r["channel_id"] for r in rows]
            cur.execute("""
                SELECT channel_id, video_id, title, views FROM (
                    SELECT channel_id, video_id, title, views,
                           ROW_NUMBER() OVER (PARTITION BY channel_id ORDER BY views DESC NULLS LAST) AS rn
                    FROM video_titles WHERE channel_id = ANY(%s)
                ) t WHERE rn <= %s ORDER BY channel_id, rn
            """, (ids, max(max_titles, max_videos)))
            by_ch: dict[str, list[dict]] = {}
            for r in cur.fetchall():
                by_ch.setdefault(r["channel_id"], []).append(dict(r))

    result = []
    for r in rows:
        try:
            recent_ids = json.loads(r.get("recent_video_ids") or "[]")
        except (json.JSONDecodeError, TypeError):
            recent_ids = []
        r["recent_video_ids"] = recent_ids

        vrows = by_ch.get(r["channel_id"], [])
        titles = []
        seen_t = set()
        for v in vrows:
            t = (v.get("title") or "").strip()
            if t and t.lower() not in seen_t:
                seen_t.add(t.lower())
                titles.append({"title": t, "views": v.get("views") or 0, "video_id": v.get("video_id")})
        best_t = (r.get("best_video_title") or "").strip()
        if best_t and best_t.lower() not in seen_t:
            titles.insert(0, {"title": best_t, "views": 0, "video_id": r.get("best_video_id")})

        thumb_ids = []
        seen_v = set()
        for v in vrows:
            vid = v.get("video_id")
            if vid and vid not in seen_v:
                seen_v.add(vid)
                thumb_ids.append(vid)
        for vid in ([r.get("best_video_id")] + list(recent_ids)):
            if vid and vid not in seen_v:
                seen_v.add(vid)
                thumb_ids.append(vid)

        r["top_titles"] = titles[:max_titles]
        r["thumb_video_ids"] = thumb_ids[:max_videos]
        r["strong_views_sum"] = sum((v.get("views") or 0) for v in vrows)
        result.append(r)
    return result


def get_channel_embeddings(channel_ids: list[str]) -> dict[str, dict]:
    """Lit les embeddings et profils Vision déjà mis en cache pour ces chaînes."""
    if not channel_ids:
        return {}
    init_db()
    with pooled_connection() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute("SELECT * FROM channel_embeddings WHERE channel_id = ANY(%s)", (list(channel_ids),))
            rows = cur.fetchall()
    out = {}
    for r in rows:
        d = dict(r)
        for col in ("title_vec", "thumb_vec", "vision_niche_vec", "vision_format_vec", "vision_profile"):
            val = d.get(col)
            if isinstance(val, str):
                try:
                    d[col] = json.loads(val)
                except (json.JSONDecodeError, TypeError):
                    d[col] = None
        out[d["channel_id"]] = d
    return out


def save_channel_embedding(channel_id: str, content_hash: str, text_model: str,
                           vision_embed_model: str, title_vec: list[float] | None,
                           thumb_vec: list[float] | None, titles_used: int,
                           thumbs_used: int) -> None:
    """Enregistre les vecteurs locaux (Couche 1) sans écraser le profil Vision (Couche 2)."""
    init_db()
    now = datetime.now(timezone.utc).isoformat()
    with pooled_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                INSERT INTO channel_embeddings (
                    channel_id, content_hash, text_model, vision_embed_model,
                    title_vec, thumb_vec, titles_used, thumbs_used, embedded_at
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (channel_id) DO UPDATE SET
                    content_hash = EXCLUDED.content_hash,
                    text_model = EXCLUDED.text_model,
                    vision_embed_model = EXCLUDED.vision_embed_model,
                    title_vec = EXCLUDED.title_vec,
                    thumb_vec = EXCLUDED.thumb_vec,
                    titles_used = EXCLUDED.titles_used,
                    thumbs_used = EXCLUDED.thumbs_used,
                    embedded_at = EXCLUDED.embedded_at
            """, (
                channel_id, content_hash, text_model, vision_embed_model,
                json.dumps(title_vec) if title_vec is not None else None,
                json.dumps(thumb_vec) if thumb_vec is not None else None,
                titles_used, thumbs_used, now,
            ))
        conn.commit()


def save_channel_vision_profile(channel_id: str, vision_hash: str, vision_model: str,
                                profile: dict, vision_niche_vec: list[float] | None = None,
                                vision_format_vec: list[float] | None = None) -> None:
    """Enregistre la fiche Vision JSON (Couche 2) et ses vecteurs dérivés."""
    init_db()
    now = datetime.now(timezone.utc).isoformat()
    with pooled_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                INSERT INTO channel_embeddings (
                    channel_id, vision_profile, vision_niche_vec, vision_format_vec,
                    vision_model, vision_hash, vision_checked_at
                ) VALUES (%s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (channel_id) DO UPDATE SET
                    vision_profile = EXCLUDED.vision_profile,
                    vision_niche_vec = COALESCE(EXCLUDED.vision_niche_vec, channel_embeddings.vision_niche_vec),
                    vision_format_vec = COALESCE(EXCLUDED.vision_format_vec, channel_embeddings.vision_format_vec),
                    vision_model = EXCLUDED.vision_model,
                    vision_hash = EXCLUDED.vision_hash,
                    vision_checked_at = EXCLUDED.vision_checked_at
            """, (
                channel_id, json.dumps(profile, ensure_ascii=False),
                json.dumps(vision_niche_vec) if vision_niche_vec is not None else None,
                json.dumps(vision_format_vec) if vision_format_vec is not None else None,
                vision_model, vision_hash, now,
            ))
        conn.commit()


def update_channel_vision_vectors(channel_id: str, vision_niche_vec: list[float] | None,
                                  vision_format_vec: list[float] | None) -> None:
    """Met à jour uniquement les vecteurs dérivés d'une fiche Vision déjà en cache."""
    init_db()
    with pooled_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                UPDATE channel_embeddings SET
                    vision_niche_vec = %s,
                    vision_format_vec = %s
                WHERE channel_id = %s
            """, (
                json.dumps(vision_niche_vec) if vision_niche_vec is not None else None,
                json.dumps(vision_format_vec) if vision_format_vec is not None else None,
                channel_id,
            ))
        conn.commit()


def replace_niche_clusters(mode: str, clusters: list[dict], window_days: int,
                           status_filter: str) -> None:
    """Remplace atomiquement tous les groupes d'un mode donné."""
    init_db()
    now = datetime.now(timezone.utc).isoformat()
    with pooled_connection() as conn:
        month_key = datetime.now(timezone.utc).strftime("%Y-%m")
        with conn.cursor() as cur:
            cur.execute("SELECT cluster_id FROM niche_clusters WHERE mode = %s AND is_hidden = TRUE", (mode,))
            hidden_ids = {r[0] for r in cur.fetchall()}
            if window_days > 1:
                cur.execute("DELETE FROM niche_cluster_members WHERE mode = %s", (mode,))
                cur.execute("DELETE FROM niche_clusters WHERE mode = %s", (mode,))

            cluster_rows = [
                (
                    cl["cluster_id"], mode, cl.get("name"), cl.get("niche_label"),
                    cl.get("format_label"), cl.get("summary"), cl.get("title_formula"),
                    cl.get("thumbnail_style"),
                    json.dumps(cl.get("active_languages") or {}, ensure_ascii=False),
                    json.dumps(cl.get("missing_languages") or [], ensure_ascii=False),
                    cl.get("opportunity_score", 0.0), cl.get("channel_count", 0),
                    cl.get("proven_count", 0), cl.get("total_strong_views", 0),
                    cl.get("median_subscribers", 0), cl.get("avg_density", 0.0),
                    cl.get("named_by", "keywords"), bool(cl.get("is_isolated", False)),
                    cl["cluster_id"] in hidden_ids, month_key,
                    window_days, status_filter, now,
                )
                for cl in clusters
            ]
            if cluster_rows:
                execute_values(
                    cur,
                    """
                    INSERT INTO niche_clusters (
                        cluster_id, mode, name, niche_label, format_label, summary,
                        title_formula, thumbnail_style, active_languages, missing_languages,
                        opportunity_score, channel_count, proven_count, total_strong_views,
                        median_subscribers, avg_density, named_by, is_isolated,
                        is_hidden, month, window_days, status_filter, updated_at
                    ) VALUES %s
                    ON CONFLICT (mode, cluster_id) DO UPDATE SET
                        mode = EXCLUDED.mode,
                        name = EXCLUDED.name,
                        niche_label = EXCLUDED.niche_label,
                        format_label = EXCLUDED.format_label,
                        summary = EXCLUDED.summary,
                        title_formula = EXCLUDED.title_formula,
                        thumbnail_style = EXCLUDED.thumbnail_style,
                        active_languages = EXCLUDED.active_languages,
                        missing_languages = EXCLUDED.missing_languages,
                        opportunity_score = EXCLUDED.opportunity_score,
                        channel_count = EXCLUDED.channel_count,
                        proven_count = EXCLUDED.proven_count,
                        total_strong_views = EXCLUDED.total_strong_views,
                        median_subscribers = EXCLUDED.median_subscribers,
                        avg_density = EXCLUDED.avg_density,
                        named_by = EXCLUDED.named_by,
                        is_isolated = EXCLUDED.is_isolated,
                        month = EXCLUDED.month,
                        window_days = EXCLUDED.window_days,
                        status_filter = EXCLUDED.status_filter,
                        updated_at = EXCLUDED.updated_at
                    """,
                    cluster_rows,
                    page_size=200,
                )

            member_rows = [
                (
                    mode, cl["cluster_id"], m["channel_id"],
                    m.get("similarity_to_center"),
                    bool(m.get("is_outlier_hint", False)),
                    m.get("outlier_reason"),
                )
                for cl in clusters
                for m in (cl.get("members") or [])
            ]
            if member_rows:
                execute_values(
                    cur,
                    """
                    INSERT INTO niche_cluster_members (
                        mode, cluster_id, channel_id, similarity_to_center,
                        is_outlier_hint, outlier_reason
                    ) VALUES %s
                    ON CONFLICT (mode, cluster_id, channel_id) DO UPDATE SET
                        similarity_to_center = EXCLUDED.similarity_to_center,
                        is_outlier_hint = EXCLUDED.is_outlier_hint,
                        outlier_reason = EXCLUDED.outlier_reason
                    """,
                    member_rows,
                    page_size=500,
                )
        conn.commit()


def list_niche_clusters(mode: str = "niche_format", include_isolated: bool = True,
                        month: str | None = None, include_hidden: bool = False) -> list[dict]:
    """Lit les groupes de niches pré-calculés pour le site web, enrichis des chaînes."""
    init_db()
    with pooled_connection() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            sql = "SELECT * FROM niche_clusters WHERE mode = %s"
            params: list = [mode]
            if not include_isolated:
                sql += " AND is_isolated = FALSE"
            if not include_hidden:
                sql += " AND COALESCE(is_hidden, FALSE) = FALSE"
            if month and month != "all":
                sql += " AND COALESCE(month, LEFT(updated_at, 7)) = %s"
                params.append(month)
            sql += " ORDER BY is_isolated ASC, opportunity_score DESC NULLS LAST, channel_count DESC"
            cur.execute(sql, params)
            clusters = [dict(r) for r in cur.fetchall()]
            if not clusters:
                return []

            cur.execute("""
                SELECT m.cluster_id, m.channel_id, m.similarity_to_center,
                       m.is_outlier_hint, m.outlier_reason,
                       c.channel_title, c.channel_url, c.channel_thumbnail_url,
                       c.channel_status, c.subscriber_count, c.video_count,
                       c.strong_video_count, c.proven_video_count, c.total_videos_checked,
                       c.density_score, c.view_sub_ratio, c.detected_language,
                       c.best_video_title, c.best_video_id, c.recent_video_ids,
                       c.first_discovered_at, c.face_ratio, c.same_face_ratio,
                       c.face_text_ratio, NULL::text AS vision_profile
                FROM niche_cluster_members m
                JOIN channels c ON c.channel_id = m.channel_id
                                WHERE m.mode = %s
                ORDER BY m.similarity_to_center DESC NULLS LAST, c.proven_video_count DESC NULLS LAST
            """, (mode,))
            members_by_cl: dict[str, list[dict]] = {}
            for r in cur.fetchall():
                d = dict(r)
                try:
                    d["recent_video_ids"] = json.loads(d.get("recent_video_ids") or "[]")
                except (json.JSONDecodeError, TypeError):
                    d["recent_video_ids"] = []
                if isinstance(d.get("vision_profile"), str):
                    try:
                        d["vision_profile"] = json.loads(d["vision_profile"])
                    except (json.JSONDecodeError, TypeError):
                        d["vision_profile"] = None
                members_by_cl.setdefault(d["cluster_id"], []).append(d)

    for cl in clusters:
        for col, default in (("active_languages", {}), ("missing_languages", [])):
            val = cl.get(col)
            if isinstance(val, str):
                try:
                    cl[col] = json.loads(val)
                except (json.JSONDecodeError, TypeError):
                    cl[col] = default
        cl["members"] = members_by_cl.get(cl["cluster_id"], [])
    return clusters




def set_niche_cluster_hidden(cluster_id: str, mode: str, hidden: bool) -> bool:
    """Masque ou restaure une niche (soft delete persistant c?t? Admin)."""
    init_db()
    with pooled_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE niche_clusters SET is_hidden = %s WHERE cluster_id = %s AND mode = %s",
                (hidden, cluster_id, mode),
            )
            updated = cur.rowcount > 0
        conn.commit()
    return updated


def list_niche_months(mode: str) -> list[str]:
    """Liste les mois disponibles ('YYYY-MM') du plus r?cent au plus ancien."""
    init_db()
    with pooled_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT DISTINCT COALESCE(month, LEFT(updated_at, 7)) AS m
                FROM niche_clusters
                WHERE mode = %s
                ORDER BY m DESC
                """,
                (mode,),
            )
            return [r[0] for r in cur.fetchall() if r[0]]


def get_niche_clustering_meta() -> dict:
    """Résumé de l'état des clusters enregistrés (utilisé par l'interface web)."""
    init_db()
    with pooled_connection() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute("""
                SELECT mode,
                       COUNT(*) FILTER (WHERE is_isolated = FALSE) AS group_count,
                       COALESCE(SUM(channel_count) FILTER (WHERE is_isolated = FALSE), 0) AS grouped_channels,
                       COALESCE(SUM(channel_count) FILTER (WHERE is_isolated = TRUE), 0) AS isolated_channels,
                       MAX(updated_at) AS updated_at,
                       MAX(window_days) AS window_days,
                       MAX(status_filter) AS status_filter
                FROM niche_clusters
                GROUP BY mode
            """)
            modes = {r["mode"]: dict(r) for r in cur.fetchall()}
            cur.execute("""
                SELECT COUNT(*) AS total_embedded,
                       COUNT(*) FILTER (WHERE vision_profile IS NOT NULL) AS total_vision
                FROM channel_embeddings
            """)
            cache = dict(cur.fetchone() or {})
    return {"modes": modes, "cache": cache}
