"""
Couche 3 — Regroupement multi-langues des chaînes par niche et format (pipeline A + B + C).

Usage :
    python -m discovery.cluster_niches                      # les 3 modes, 30 derniers jours, PROVEN
    python -m discovery.cluster_niches --no-llm             # 100 % local (Couche 1 seule)
    python -m discovery.cluster_niches --mode niche_format  # un seul mode
    python -m discovery.cluster_niches --days 30 --status PROVEN
    python -m discovery.cluster_niches --threshold 0.74     # ajuster la granularité
    python -m discovery.cluster_niches --dry-run            # affiche les groupes sans écrire en base
    python -m discovery.cluster_niches --export groups.json # exporte aussi en JSON lisible
"""

import argparse
import hashlib
import json
import re
import statistics
import time
from collections import Counter

import numpy as np
from dotenv import load_dotenv

from config import niche_settings as cfg

load_dotenv()

_MULTILINGUAL_STOPWORDS = {
    # en
    "the", "and", "for", "that", "this", "with", "from", "your", "have", "what", "when", "where",
    "why", "how", "who", "are", "was", "were", "will", "into", "about", "more", "than", "then",
    "they", "them", "their", "just", "ever", "never", "really", "actually", "every", "most", "you",
    "not", "but", "all", "can", "out", "new", "one", "two", "its", "his", "her", "our", "video",
    # es
    "que", "los", "las", "del", "una", "por", "para", "con", "como", "mas", "pero", "sobre", "todo",
    "esta", "este", "son", "fue", "muy", "sin", "sus", "ese", "esa", "esto", "entre", "desde",
    # fr
    "les", "des", "une", "pour", "dans", "sur", "par", "plus", "avec", "tout", "tous", "cette",
    "sont", "mais", "comme", "vous", "nous", "leur", "fait", "sans", "etre", "avoir", "comment",
    "pourquoi", "quoi", "quand", "est", "qui", "pas", "aux", "ces",
    # de
    "der", "die", "das", "und", "ist", "den", "von", "mit", "fur", "ein", "eine", "nicht", "wie",
    "war", "was", "auf", "aus", "bei", "noch", "nur", "uber", "nach", "auch", "sich", "dem",
    # ru
    "что", "как", "это", "все", "для", "или", "при", "его", "она", "они", "так", "уже", "без",
    "под", "про", "где", "кто", "чем", "почему", "если", "было", "были", "мой", "твой",
}

_SIGNAL_TO_COL = {
    "title": "title_vec",
    "thumb": "thumb_vec",
    "vision_niche": "vision_niche_vec",
    "vision_format": "vision_format_vec",
}


# ---------------------------------------------------------------------------
# Similarité multi-signaux (titres + miniatures + fiche Vision)
# ---------------------------------------------------------------------------

def _as_unit_vec(raw) -> np.ndarray | None:
    if not raw:
        return None
    arr = np.asarray(raw, dtype=np.float32)
    if arr.ndim != 1 or arr.size == 0:
        return None
    norm = float(np.linalg.norm(arr))
    if norm <= 1e-12:
        return None
    return arr / norm


def build_similarity_matrix(channel_ids: list[str], embeddings: dict[str, dict],
                            weights: dict[str, float]) -> tuple[np.ndarray, float]:
    """
    Construit la matrice de similarité cosinus (N x N) entre chaînes.
    Pour chaque paire, seuls les signaux présents chez les deux chaînes sont utilisés
    (et leurs poids sont renormalisés à 1). Retourne (sim_matrix, vision_coverage).
    """
    n = len(channel_ids)
    if n == 0:
        return np.zeros((0, 0), dtype=np.float32), 0.0

    vecs: dict[str, list[np.ndarray | None]] = {}
    for sig, w in weights.items():
        if w <= 0:
            continue
        col = _SIGNAL_TO_COL[sig]
        vecs[sig] = [_as_unit_vec((embeddings.get(cid) or {}).get(col)) for cid in channel_ids]

    sim_sum = np.zeros((n, n), dtype=np.float32)
    w_sum = np.zeros((n, n), dtype=np.float32)

    for sig, vlist in vecs.items():
        w = float(weights[sig])
        present_idx = [i for i, v in enumerate(vlist) if v is not None]
        if len(present_idx) < 2:
            continue
        mat = np.vstack([vlist[i] for i in present_idx])
        dots = np.clip(mat @ mat.T, -1.0, 1.0)
        # Re-projette dans la matrice globale
        ix = np.ix_(present_idx, present_idx)
        sim_sum[ix] += w * dots
        w_sum[ix] += w

    sim = np.zeros((n, n), dtype=np.float32)
    valid = w_sum > 0
    sim[valid] = np.clip(sim_sum[valid] / w_sum[valid], -1.0, 1.0)
    np.fill_diagonal(sim, 1.0)

    has_vision = sum(
        1 for cid in channel_ids
        if (embeddings.get(cid) or {}).get("vision_niche_vec")
        or (embeddings.get(cid) or {}).get("vision_format_vec")
    )
    return sim, has_vision / float(n)


# ---------------------------------------------------------------------------
# Clustering agglomératif (linkage moyen, déterministe, sans k fixe)
# ---------------------------------------------------------------------------

def _avg_linkage_fallback(dist: np.ndarray, dist_threshold: float) -> list[int]:
    """Repli NumPy pur (même logique average-linkage que scikit-learn) si sklearn manque."""
    n = dist.shape[0]
    clusters = {i: [i] for i in range(n)}
    while len(clusters) > 1:
        keys = list(clusters.keys())
        best_pair = None
        best_d = dist_threshold + 1e-9
        for a_i in range(len(keys)):
            ka = keys[a_i]
            ma = clusters[ka]
            for b_i in range(a_i + 1, len(keys)):
                kb = keys[b_i]
                mb = clusters[kb]
                d = float(dist[np.ix_(ma, mb)].mean())
                if d < best_d:
                    best_d = d
                    best_pair = (ka, kb)
        if best_pair is None or best_d > dist_threshold:
            break
        ka, kb = best_pair
        clusters[ka].extend(clusters[kb])
        del clusters[kb]
    labels = [0] * n
    for lbl, members in enumerate(clusters.values()):
        for idx in members:
            labels[idx] = lbl
    return labels


def cluster_similarity_matrix(sim: np.ndarray, threshold: float) -> list[int]:
    """Regroupe les indices dont la similarité cosinus moyenne >= threshold."""
    n = sim.shape[0]
    if n == 0:
        return []
    if n == 1:
        return [0]
    dist = np.clip(1.0 - sim, 0.0, 2.0)
    np.fill_diagonal(dist, 0.0)
    dist_threshold = max(0.0, min(2.0, 1.0 - threshold))

    try:
        from sklearn.cluster import AgglomerativeClustering
        model = AgglomerativeClustering(
            n_clusters=None,
            metric="precomputed",
            linkage="average",
            distance_threshold=dist_threshold,
        )
        return [int(x) for x in model.fit_predict(dist)]
    except ImportError:
        return _avg_linkage_fallback(dist, dist_threshold)


# ---------------------------------------------------------------------------
# Nommage de secours (100 % local) & score d'opportunité
# ---------------------------------------------------------------------------

def _top_keywords(members: list[dict], limit: int = 4) -> list[str]:
    counts: Counter = Counter()
    for m in members:
        seen_in_ch = set()
        for t in (m.get("top_titles") or [])[:8]:
            words = re.findall(r"[^\W\d_]{4,}", (t.get("title") or "").lower(), flags=re.UNICODE)
            for w in words:
                if w not in _MULTILINGUAL_STOPWORDS and w not in seen_in_ch:
                    seen_in_ch.add(w)
                    counts[w] += 1
    return [w for w, c in counts.most_common(limit) if c >= 2] or [w for w, _ in counts.most_common(limit)]


def fallback_cluster_meta(members: list[dict], mode: str) -> dict:
    """Construit un nom lisible sans LLM (priorité aux fiches Vision si présentes, sinon mots-clés)."""
    niches = Counter(
        (m.get("vision_profile") or {}).get("niche", "").strip()
        for m in members if (m.get("vision_profile") or {}).get("niche")
    )
    formats = Counter(
        (m.get("vision_profile") or {}).get("format", "").strip()
        for m in members if (m.get("vision_profile") or {}).get("format")
    )
    top_niche = niches.most_common(1)[0][0] if niches else ""
    top_format = formats.most_common(1)[0][0] if formats else ""

    if mode == "format_only" and top_format:
        name = top_format
    elif mode == "niche_only" and top_niche:
        name = top_niche
    elif top_niche and top_format:
        name = f"{top_niche} — {top_format}"
    elif top_niche:
        name = top_niche
    elif top_format:
        name = top_format
    else:
        kws = _top_keywords(members, limit=3)
        name = " / ".join(w.capitalize() for w in kws) if kws else "Similar Channels"

    styles = [
        (m.get("vision_profile") or {}).get("visual_style", "").strip()
        for m in members if (m.get("vision_profile") or {}).get("visual_style")
    ]
    patterns = [
        (m.get("vision_profile") or {}).get("title_pattern", "").strip()
        for m in members if (m.get("vision_profile") or {}).get("title_pattern")
    ]
    return {
        "name": name[:100],
        "niche_label": top_niche[:80],
        "format_label": top_format[:100],
        "summary": "",
        "title_formula": patterns[0][:200] if patterns else "",
        "thumbnail_style": styles[0][:240] if styles else "",
        "outliers": [],
        "named_by": "vision_cache" if (top_niche or top_format) else "keywords",
    }


def compute_opportunity_score(channel_count: int, total_strong_views: int,
                              active_lang_count: int, avg_density: float,
                              median_subs: int) -> float:
    """Score d'opportunité de 0 à 100 (validation, traction, multi-langues, densité, taille)."""
    s_count = min(1.0, channel_count / float(cfg.OPP_MAX_CHANNELS)) * 30.0
    s_views = min(1.0, max(0, total_strong_views) / float(cfg.OPP_MAX_STRONG_VIEWS)) * 25.0
    s_langs = min(1.0, active_lang_count / 3.0) * 20.0
    s_dens = min(1.0, max(0.0, avg_density) / 0.50) * 15.0
    if median_subs <= 0:
        s_size = 5.0
    elif median_subs <= 25_000:
        s_size = 10.0
    elif median_subs >= 250_000:
        s_size = 2.0
    else:
        s_size = 10.0 - 8.0 * ((median_subs - 25_000) / 225_000.0)
    return round(s_count + s_views + s_langs + s_dens + s_size, 1)


def _stable_cluster_id(mode: str, channel_ids: list[str]) -> str:
    raw = mode + ":" + ",".join(sorted(channel_ids))
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:12]


# ---------------------------------------------------------------------------
# Construction complète d'un mode de regroupement
# ---------------------------------------------------------------------------

def build_clusters_for_mode(mode: str, channels: list[dict], embeddings: dict[str, dict],
                            llm_config: dict | None = None,
                            threshold_override: float | None = None) -> list[dict]:
    """Produit la liste ordonnée des groupes (et du bac 'Isolées') pour un mode donné."""
    mcfg = cfg.CLUSTERING_MODES[mode]
    ids = [c["channel_id"] for c in channels]
    by_id = {c["channel_id"]: c for c in channels}

    sim, vision_coverage = build_similarity_matrix(ids, embeddings, mcfg["weights"])
    if threshold_override is not None:
        threshold = threshold_override
    else:
        threshold = mcfg["threshold"] if vision_coverage >= 0.4 else mcfg["threshold_local_only"]

    print(f"\n--- Mode '{mcfg['label']}' ({mode}) | seuil={threshold:.2f} | couv. Vision={vision_coverage:.0%} ---")
    labels = cluster_similarity_matrix(sim, threshold)

    buckets: dict[int, list[int]] = {}
    for idx, lbl in enumerate(labels):
        buckets.setdefault(lbl, []).append(idx)

    clusters = []
    isolated_indices = []
    for indices in buckets.values():
        if len(indices) < cfg.MIN_CLUSTER_SIZE:
            isolated_indices.extend(indices)
            continue

        members = []
        for idx in indices:
            cid = ids[idx]
            ch = dict(by_id[cid])
            ch["vision_profile"] = (embeddings.get(cid) or {}).get("vision_profile")
            others = [j for j in indices if j != idx]
            sim_center = float(sim[idx, others].mean()) if others else 1.0
            ch["similarity_to_center"] = round(sim_center, 3)
            members.append(ch)
        members.sort(key=lambda m: (-m["similarity_to_center"], -(m.get("proven_video_count") or 0)))

        # Statistiques & arbitrage multi-langues
        lang_counts = Counter((m.get("detected_language") or "inconnu").lower() for m in members)
        active_languages = dict(lang_counts.most_common())
        missing_languages = [l for l in cfg.LANGUAGES if l not in active_languages]

        total_views = sum(int(m.get("strong_views_sum") or 0) for m in members)
        densities = [float(m.get("density_score") or 0.0) for m in members]
        avg_density = round(sum(densities) / len(densities), 3) if densities else 0.0
        subs = [int(m.get("subscriber_count") or 0) for m in members if (m.get("subscriber_count") or 0) > 0]
        median_subs = int(statistics.median(subs)) if subs else 0
        proven_count = sum(1 for m in members if (m.get("channel_status") or "").upper() == "PROVEN")
        opp = compute_opportunity_score(len(members), total_views, len(active_languages), avg_density, median_subs)

        # Nommage & détection d'intrus (Couche 3)
        meta = None
        named_by = "keywords"
        if llm_config:
            from discovery.vision_profiler import name_and_audit_cluster
            meta = name_and_audit_cluster(mode, members, llm_config)
            if meta:
                named_by = f"llm:{llm_config['provider']}"
                if cfg.LLM_DELAY_SECONDS > 0:
                    time.sleep(cfg.LLM_DELAY_SECONDS * 0.5)
        if not meta:
            meta = fallback_cluster_meta(members, mode)
            named_by = meta.pop("named_by", "keywords")

        outlier_map = {o["channel_id"]: o["reason"] for o in (meta.get("outliers") or [])}
        member_rows = [
            {
                "channel_id": m["channel_id"],
                "similarity_to_center": m["similarity_to_center"],
                "is_outlier_hint": m["channel_id"] in outlier_map,
                "outlier_reason": outlier_map.get(m["channel_id"]),
            }
            for m in members
        ]

        cid_cluster = _stable_cluster_id(mode, [m["channel_id"] for m in members])
        clusters.append({
            "cluster_id": cid_cluster,
            "mode": mode,
            "name": meta["name"],
            "niche_label": meta.get("niche_label") or "",
            "format_label": meta.get("format_label") or "",
            "summary": meta.get("summary") or "",
            "title_formula": meta.get("title_formula") or "",
            "thumbnail_style": meta.get("thumbnail_style") or "",
            "active_languages": active_languages,
            "missing_languages": missing_languages,
            "opportunity_score": opp,
            "channel_count": len(members),
            "proven_count": proven_count,
            "total_strong_views": total_views,
            "median_subscribers": median_subs,
            "avg_density": avg_density,
            "named_by": named_by,
            "is_isolated": False,
            "members": member_rows,
            "_preview_titles": [m.get("channel_title") or m["channel_id"] for m in members],
        })

    clusters.sort(key=lambda c: (-c["opportunity_score"], -c["channel_count"]))

    if isolated_indices:
        iso_members = [
            {
                "channel_id": ids[idx],
                "similarity_to_center": 0.0,
                "is_outlier_hint": False,
                "outlier_reason": None,
            }
            for idx in isolated_indices
        ]
        lang_counts = Counter((by_id[ids[idx]].get("detected_language") or "inconnu").lower() for idx in isolated_indices)
        clusters.append({
            "cluster_id": "isolated",
            "mode": mode,
            "name": "Isolées / Uniques",
            "niche_label": "",
            "format_label": "",
            "summary": "Chaînes encore uniques ce mois-ci (premiers signaux à surveiller).",
            "title_formula": "",
            "thumbnail_style": "",
            "active_languages": dict(lang_counts.most_common()),
            "missing_languages": [],
            "opportunity_score": 0.0,
            "channel_count": len(iso_members),
            "proven_count": sum(
                1 for idx in isolated_indices if (by_id[ids[idx]].get("channel_status") or "").upper() == "PROVEN"
            ),
            "total_strong_views": sum(int(by_id[ids[idx]].get("strong_views_sum") or 0) for idx in isolated_indices),
            "median_subscribers": 0,
            "avg_density": 0.0,
            "named_by": "system",
            "is_isolated": True,
            "members": iso_members,
            "_preview_titles": [by_id[ids[idx]].get("channel_title") or ids[idx] for idx in isolated_indices],
        })

    real_groups = [c for c in clusters if not c["is_isolated"]]
    print(f"  Résultat : {len(real_groups)} groupe(s) formé(s), {len(isolated_indices)} chaîne(s) isolée(s).")
    for g in real_groups[:15]:
        langs = ", ".join(f"{k.upper()}({v})" for k, v in g["active_languages"].items())
        miss = ", ".join(l.upper() for l in g["missing_languages"]) or "aucune"
        print(f"    [{g['opportunity_score']:5.1f}] {g['name']} ({g['channel_count']} ch.) | "
              f"langues: {langs} | manquantes: {miss}")
        print(f"            -> {', '.join(g['_preview_titles'][:6])}")
    return clusters


# ---------------------------------------------------------------------------
# Exécution CLI
# ---------------------------------------------------------------------------

def run(modes: list[str], days: int, status: str, use_llm: bool, dry_run: bool,
        threshold: float | None, max_vision: int, force_embed: bool,
        force_vision: bool, export_path: str | None, limit: int | None = None, lang: str | None = None, incremental: bool = False) -> None:
    from discovery import database as db
    from discovery.niche_embeddings import LocalEmbedder, ensure_layer1_embeddings
    from discovery.vision_profiler import ensure_layer2_profiles, resolve_llm_config

    print(f"{'#' * 62}\n# REGROUPEMENT DES NICHES (fenêtre={days}j, statut={status})\n{'#' * 62}\n")

    channels = db.list_channels_for_clustering(
        days=days, status=status, lang=lang,
        max_titles=cfg.MAX_TITLES_PER_CHANNEL,
        max_videos=cfg.MAX_THUMBNAILS_PER_CHANNEL,
    )
    if days == 1:
        from datetime import datetime, timezone
        today_str = datetime.now(timezone.utc).date().isoformat()
        channels = [
            c for c in channels
            if str(c.get("first_discovered_at") or "").startswith(today_str)
        ]
    if limit is not None and limit > 0:
        channels = channels[:limit]
    print(f"Chaînes chargées : {len(channels)}" + (f" (limité à {limit})" if limit else ""))
    min_needed = 1 if incremental else 2
    if len(channels) < min_needed:
        print(f"Pas assez de cha?nes pour former des groupes (minimum {min_needed}).")
        return

    cached = db.get_channel_embeddings([c["channel_id"] for c in channels])
    embedder = LocalEmbedder()

    # Couche 1 : embeddings locaux (titres multilingues + miniatures CLIP/SigLIP)
    cached = ensure_layer1_embeddings(
        channels, cached, embedder,
        save_fn=db.save_channel_embedding,
        force=force_embed,
    )

    # Couche 2 : fiches Vision JSON (planche-contact) + vectorisation locale
    llm_config = resolve_llm_config() if use_llm else None
    if not use_llm:
        print("  Mode --no-llm : Couche 2 et nommage LLM désactivés (100 % local).")
    cached = ensure_layer2_profiles(
        channels, cached, llm_config, embedder,
        save_vision_fn=db.save_channel_vision_profile,
        update_vecs_fn=db.update_channel_vision_vectors,
        max_new=max_vision,
        force=force_vision,
    )

    # Couche 3 : clustering multi-vues + nommage & contrôle qualité
    all_output = {}
    for mode in modes:
        if incremental:
            clusters = assign_incremental_for_mode(
                mode, channels, cached,
                db=db,
                llm_config=llm_config,
                threshold_override=threshold,
            )
        else:
            clusters = build_clusters_for_mode(
                mode, channels, cached,
                llm_config=llm_config,
                threshold_override=threshold,
            )
        # Retire le champ interne de preview avant sauvegarde/export
        clean_clusters = [{k: v for k, v in cl.items() if not k.startswith("_")} for cl in clusters]
        all_output[mode] = clean_clusters
        if not dry_run:
            db.replace_niche_clusters(mode, clean_clusters, window_days=days, status_filter=status)

    if dry_run:
        print("\n(Mode --dry-run : aucun groupe écrit en base.)")
    else:
        print(f"\nGroupes enregistrés en base PostgreSQL pour : {', '.join(modes)}.")

    if export_path:
        with open(export_path, "w", encoding="utf-8") as f:
            json.dump(all_output, f, ensure_ascii=False, indent=2)
        print(f"Export JSON écrit : {export_path}")




def assign_incremental_for_mode(
    mode: str,
    new_channels: list[dict],
    cached_new: dict[str, dict],
    db,
    llm_config: dict | None = None,
    threshold_override: float | None = None,
) -> list[dict]:
    """Charge les groupes existants sans les re-m?langer et range uniquement new_channels."""
    mode_cfg = cfg.CLUSTERING_MODES[mode]
    threshold = threshold_override if threshold_override is not None else mode_cfg.get("threshold", 0.78)
    weights = mode_cfg.get("weights", {"thumb": 0.55, "vision_format": 0.45})

    existing = db.list_niche_clusters(mode=mode, include_isolated=False) or []
    existing_cids = set()
    for cl in existing:
        for cid in cl.get("channel_ids") or []:
            existing_cids.add(cid)

    # Embeddings des cha?nes d?j? rang?es (lecture seule)
    cached_all = dict(cached_new)
    if existing_cids:
        cached_all.update(db.get_channel_embeddings(list(existing_cids)))

    # ?viter de r?-assigner une cha?ne d?j? pr?sente dans un des 177 groupes
    unseen_new = [c for c in new_channels if c["channel_id"] not in existing_cids]
    print(f"  [INCREMENTAL {mode}] {len(existing)} groupes existants charg?s | {len(unseen_new)} nouvelles cha?nes ? ranger (seuil={threshold})")

    if not unseen_new:
        return existing

    # Pr?parer les groupes existants sous forme modifiable en m?moire
    clusters_by_id = {}
    for cl in existing:
        cl_copy = dict(cl)
        cl_copy["channel_ids"] = list(cl.get("channel_ids") or [])
        clusters_by_id[cl_copy["cluster_id"]] = cl_copy

    leftovers = []
    assigned_count = 0

    for ch in unseen_new:
        cid = ch["channel_id"]
        best_cl_id = None
        best_sim = -1.0

        for cl_id, cl in clusters_by_id.items():
            members = cl["channel_ids"]
            if not members:
                continue
            pair_ids = [cid] + members
            sim_mat = build_similarity_matrix(pair_ids, cached_all, weights=weights)
            # Similarit? moyenne entre la nouvelle cha?ne (index 0) et les membres du groupe
            mean_sim = float(np.mean(sim_mat[0, 1:]))
            if mean_sim > best_sim:
                best_sim = mean_sim
                best_cl_id = cl_id

        if best_cl_id is not None and best_sim >= threshold:
            clusters_by_id[best_cl_id]["channel_ids"].append(cid)
            clusters_by_id[best_cl_id]["channel_count"] = len(clusters_by_id[best_cl_id]["channel_ids"])
            assigned_count += 1
        else:
            leftovers.append(ch)

    print(f"  [INCREMENTAL {mode}] {assigned_count} cha?ne(s) ajout?e(s) aux groupes existants | {len(leftovers)} restante(s).")

    final_clusters = list(clusters_by_id.values())

    # Pour les cha?nes restantes : si >= 2 se ressemblent, on cr?e de nouveaux groupes nomm?s par Gemini
    if len(leftovers) >= 2:
        new_clusters = build_clusters_for_mode(
            mode, leftovers, cached_new,
            llm_config=llm_config,
            threshold_override=threshold,
        )
        final_clusters.extend(new_clusters)
    elif len(leftovers) == 1:
        # 1 seule cha?ne isol?e : on passe par build_clusters_for_mode pour respecter le format DB
        iso_clusters = build_clusters_for_mode(
            mode, leftovers, cached_new,
            llm_config=None,
            threshold_override=threshold,
        )
        final_clusters.extend(iso_clusters)

    return final_clusters


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Regroupement multi-langues des chaînes par niche et format.")
    parser.add_argument("--mode", default="all",
                        choices=["all"] + list(cfg.CLUSTERING_MODES.keys()),
                        help="mode de clustering (défaut : all = les 3 vues)")
    parser.add_argument("--days", type=int, default=cfg.WINDOW_DAYS,
                        help=f"fenêtre de découverte en jours (défaut : {cfg.WINDOW_DAYS})")
    parser.add_argument("--lang", default=None, help="Filtrer par langue (ex: en, es, en,es)")
    parser.add_argument("--status", default=cfg.STATUS_FILTER,
                        help=f"filtre statut des chaînes (défaut : {cfg.STATUS_FILTER})")
    parser.add_argument("--threshold", type=float, default=None,
                        help="forcer le seuil de similarité cosinus (ex: 0.72)")
    parser.add_argument("--max-vision", type=int, default=cfg.VISION_MAX_CHANNELS_PER_RUN,
                        help=f"nombre max de nouvelles analyses Vision par passage (défaut : {cfg.VISION_MAX_CHANNELS_PER_RUN})")
    parser.add_argument("--no-llm", action="store_true", help="100 %% local, sans appel LLM/Vision")
    parser.add_argument("--force-embed", action="store_true", help="recalculer tous les vecteurs locaux")
    parser.add_argument("--force-vision", action="store_true", help="refaire les analyses Vision déjà en cache")
    parser.add_argument("--dry-run", action="store_true", help="afficher sans enregistrer les groupes en base")
    parser.add_argument("--limit", type=int, default=None, help="limiter aux N chaînes les plus récentes (pour test rapide)")
    parser.add_argument("--export", default=None, help="exporter les groupes en JSON vers ce chemin")
    parser.add_argument("--incremental", action="store_true", help="charger les groupes existants et ranger uniquement les nouvelles cha?nes")
    args = parser.parse_args()

    selected_modes = list(cfg.CLUSTERING_MODES.keys()) if args.mode == "all" else [args.mode]
    run(
        modes=selected_modes,
        days=args.days,
        status=args.status, lang=args.lang,
        use_llm=not args.no_llm,
        dry_run=args.dry_run,
        threshold=args.threshold,
        max_vision=args.max_vision,
        force_embed=args.force_embed,
        force_vision=args.force_vision,
        export_path=args.export,
        limit=args.limit,
        incremental=args.incremental,
    )
