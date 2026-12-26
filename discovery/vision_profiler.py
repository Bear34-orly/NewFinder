"""
Couches 2 & 3 — Profiler Vision sur planche-contact + Nommage & contrôle qualité par groupe.

Compatible avec tout fournisseur OpenAI-compatible (zéro dépendance SDK externe) :
  1. Variables explicites : VISION_API_KEY, VISION_API_BASE, VISION_MODEL
  2. Sinon GEMINI_API_KEY   (endpoint OpenAI-compatible Google AI Studio, free tier)
  3. Sinon OPENROUTER_API_KEY (modèles `:free`)
  4. Sinon None -> fallback silencieux et propre sur la Couche 1 (100 % local).
"""

import base64
import hashlib
import io
import json
import os
import re
import time

import requests
from dotenv import load_dotenv
from PIL import Image, ImageOps

from config import niche_settings as cfg
from discovery.niche_embeddings import download_thumbnails

load_dotenv()


# ---------------------------------------------------------------------------
# Résolution du fournisseur (neutre / interchangeable en 1 variable .env)
# ---------------------------------------------------------------------------

def resolve_llm_config() -> dict | None:
    """Retourne {api_key, api_base, model, provider} ou None si aucune clé n'est configurée."""
    vision_key = (os.environ.get("VISION_API_KEY") or "").strip()
    if vision_key:
        base = (os.environ.get("VISION_API_BASE") or cfg.GEMINI_OPENAI_BASE).strip()
        model = (os.environ.get("VISION_MODEL") or cfg.GEMINI_DEFAULT_MODEL).strip()
        return {"api_key": vision_key, "api_base": base.rstrip("/"), "model": model, "provider": "custom"}

    gemini_key = (os.environ.get("GEMINI_API_KEY") or "").strip()
    if gemini_key:
        model = (os.environ.get("VISION_MODEL") or cfg.GEMINI_DEFAULT_MODEL).strip()
        return {
            "api_key": gemini_key,
            "api_base": cfg.GEMINI_OPENAI_BASE.rstrip("/"),
            "model": model,
            "provider": "gemini",
        }

    openrouter_key = (os.environ.get("OPENROUTER_API_KEY") or "").strip()
    if openrouter_key:
        model = (os.environ.get("VISION_MODEL") or cfg.OPENROUTER_DEFAULT_MODEL).strip()
        return {
            "api_key": openrouter_key,
            "api_base": cfg.OPENROUTER_OPENAI_BASE.rstrip("/"),
            "model": model,
            "provider": "openrouter",
        }
    return None


def compute_vision_hash(channel: dict, model: str) -> str:
    titles = [t["title"] for t in (channel.get("top_titles") or [])[:8]]
    thumbs = list(channel.get("thumb_video_ids") or [])[: cfg.CONTACT_SHEET_MAX_THUMBS]
    payload = "|".join([model, "||".join(titles), ",".join(thumbs)])
    return hashlib.sha1(payload.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# Planche-contact (1 seule image pour 4 à 6 miniatures = coût divisé par 4–6)
# ---------------------------------------------------------------------------

def make_contact_sheet(images: list[Image.Image],
                       tile_w: int = cfg.CONTACT_SHEET_TILE_W,
                       tile_h: int = cfg.CONTACT_SHEET_TILE_H,
                       gap: int = 6) -> bytes | None:
    """Assemble 1 à 6 miniatures en une grille propre JPEG et retourne ses octets."""
    imgs = [im.convert("RGB") for im in (images or []) if im is not None][: cfg.CONTACT_SHEET_MAX_THUMBS]
    if not imgs:
        return None
    n = len(imgs)
    if n == 1:
        cols, rows = 1, 1
    elif n <= 2:
        cols, rows = 2, 1
    elif n <= 4:
        cols, rows = 2, 2
    else:
        cols, rows = cfg.CONTACT_SHEET_COLS, (n + cfg.CONTACT_SHEET_COLS - 1) // cfg.CONTACT_SHEET_COLS

    canvas_w = cols * tile_w + (cols + 1) * gap
    canvas_h = rows * tile_h + (rows + 1) * gap
    canvas = Image.new("RGB", (canvas_w, canvas_h), (18, 18, 18))

    for idx, im in enumerate(imgs):
        r, c = divmod(idx, cols)
        fitted = ImageOps.fit(im, (tile_w, tile_h), method=Image.Resampling.LANCZOS)
        x = gap + c * (tile_w + gap)
        y = gap + r * (tile_h + gap)
        canvas.paste(fitted, (x, y))

    buf = io.BytesIO()
    canvas.save(buf, format="JPEG", quality=cfg.CONTACT_SHEET_JPEG_QUALITY, optimize=True)
    return buf.getvalue()


def _data_uri(jpeg_bytes: bytes) -> str:
    return "data:image/jpeg;base64," + base64.b64encode(jpeg_bytes).decode("ascii")


# ---------------------------------------------------------------------------
# Appels HTTP OpenAI-compatible + parsing JSON robuste
# ---------------------------------------------------------------------------

def extract_json(text: str) -> dict | None:
    """Extrait un objet JSON d'une réponse LLM même si elle est entourée de ```json ... ```."""
    if not text:
        return None
    raw = text.strip()
    raw = re.sub(r"^```(?:json)?\s*", "", raw, flags=re.IGNORECASE)
    raw = re.sub(r"\s*```$", "", raw)
    try:
        obj = json.loads(raw)
        return obj if isinstance(obj, dict) else None
    except json.JSONDecodeError:
        pass
    m = re.search(r"\{.*\}", raw, flags=re.DOTALL)
    if not m:
        return None
    try:
        obj = json.loads(m.group(0))
        return obj if isinstance(obj, dict) else None
    except json.JSONDecodeError:
        return None


def call_chat_json(config: dict, messages: list[dict],
                   max_tokens: int = 700, temperature: float = 0.1) -> dict | None:
    """Appelle /chat/completions et retourne le JSON parsé (ou None en cas d'erreur)."""
    url = config["api_base"] + "/chat/completions"
    headers = {
        "Authorization": f"Bearer {config['api_key']}",
        "Content-Type": "application/json",
    }
    body = {
        "model": config["model"],
        "messages": messages,
        "temperature": temperature,
        "max_tokens": max_tokens,
    }
    # Certains modèles compatibles OpenAI supportent response_format json_object
    if config.get("provider") in ("gemini", "custom"):
        body["response_format"] = {"type": "json_object"}

    for attempt in range(1, cfg.LLM_MAX_RETRIES + 1):
        try:
            resp = requests.post(url, headers=headers, json=body, timeout=cfg.LLM_TIMEOUT)
            if resp.status_code == 400 and "response_format" in body:
                # Repli immédiat si le modèle refuse response_format
                body.pop("response_format", None)
                continue
            if resp.status_code == 429 or resp.status_code >= 500:
                if attempt < cfg.LLM_MAX_RETRIES:
                    time.sleep(2.5 * attempt)
                    continue
                print(f"    [!] API LLM HTTP {resp.status_code} ({resp.text[:120]})")
                return None
            if resp.status_code != 200:
                print(f"    [!] API LLM HTTP {resp.status_code} ({resp.text[:160]})")
                return None
            data = resp.json()
            content = data["choices"][0]["message"]["content"]
            parsed = extract_json(content)
            if parsed is None:
                print(f"    [!] JSON illisible reçu du LLM : {str(content)[:140]}")
            return parsed
        except (requests.RequestException, KeyError, IndexError, ValueError) as e:
            if attempt < cfg.LLM_MAX_RETRIES:
                time.sleep(2.0 * attempt)
                continue
            print(f"    [!] Erreur appel LLM ({type(e).__name__}: {e})")
            return None
    return None


# ---------------------------------------------------------------------------
# Couche 2 : Fiche structurée par chaîne (en anglais pour normaliser les langues)
# ---------------------------------------------------------------------------

_PROFILE_PROMPT = """You are a YouTube niche and format analyst.
You receive a contact sheet showing several top video thumbnails from ONE YouTube channel, plus its top video titles (which may be in English, Spanish, French, German, or Russian).

Return ONLY a valid JSON object in ENGLISH (even if titles or thumbnail text are in another language) with these exact keys:
{
  "niche": "2-4 words broad topic (e.g. Military History, Personal Finance, Psychology, Tech News, Survival)",
  "sub_niche": "2-5 words specific angle (e.g. WW2 Tactical Battles, Quiet Wealth Habits, Dark Manipulation Tactics)",
  "format": "2-5 words repeatable video format (e.g. Animated Map Documentary, Stickman Explainer, AI Historical Storytelling, Listicle Breakdown, Case Study Essay)",
  "visual_style": "short description of recurring thumbnail art style, palette, composition (e.g. dark map with red arrows, beige minimalist cartoon, split-screen before/after, high-contrast 3D render)",
  "title_pattern": "abstract reusable title template (e.g. How [Entity] Really [Action] in [Time])",
  "thumbnail_text_style": "text treatment on thumbnails including translated feel (e.g. 2-3 bold yellow/white words, huge number, no text)",
  "is_faceless_hint": true,
  "confidence": 0.0
}

Rules:
- is_faceless_hint: false ONLY if a recurring real creator/host clearly appears on camera in multiple thumbnails; true for AI art, stock photos, historical figures, cartoons, maps, objects, etc.
- confidence: float between 0 and 1 indicating how clear the niche and format are.
- Focus on what makes this channel comparable to competitors regardless of language."""


def _clean_profile(raw: dict) -> dict | None:
    if not isinstance(raw, dict):
        return None
    niche = str(raw.get("niche") or "").strip()
    fmt = str(raw.get("format") or "").strip()
    if not niche and not fmt:
        return None
    hint = raw.get("is_faceless_hint")
    if not isinstance(hint, bool):
        hint = None
    try:
        conf = float(raw.get("confidence", 0.7))
        conf = max(0.0, min(1.0, conf))
    except (TypeError, ValueError):
        conf = 0.7
    return {
        "niche": niche[:80],
        "sub_niche": str(raw.get("sub_niche") or "").strip()[:100],
        "format": fmt[:100],
        "visual_style": str(raw.get("visual_style") or "").strip()[:220],
        "title_pattern": str(raw.get("title_pattern") or "").strip()[:160],
        "thumbnail_text_style": str(raw.get("thumbnail_text_style") or "").strip()[:140],
        "is_faceless_hint": hint,
        "confidence": round(conf, 2),
    }


def profile_channel_vision(channel: dict, config: dict) -> dict | None:
    """Analyse 1 chaîne via une seule planche-contact + ses meilleurs titres."""
    titles = [t["title"] for t in (channel.get("top_titles") or [])[:8] if t.get("title")]
    lang = channel.get("detected_language") or "unknown"
    imgs = download_thumbnails(channel.get("thumb_video_ids") or [], cfg.CONTACT_SHEET_MAX_THUMBS)
    sheet = make_contact_sheet(imgs)

    user_text = (
        f"Channel: {channel.get('channel_title') or 'Unknown'}\n"
        f"Detected language: {lang}\n"
        f"Top video titles:\n" + "\n".join(f"- {t}" for t in titles)
    )
    content: list[dict] = [{"type": "text", "text": user_text}]
    if sheet:
        content.append({"type": "image_url", "image_url": {"url": _data_uri(sheet)}})

    messages = [
        {"role": "system", "content": _PROFILE_PROMPT},
        {"role": "user", "content": content},
    ]
    raw = call_chat_json(config, messages, max_tokens=500, temperature=0.1)
    return _clean_profile(raw) if raw else None


def ensure_layer2_profiles(channels: list[dict], cached: dict[str, dict],
                           config: dict | None, embedder, save_vision_fn,
                           update_vecs_fn, max_new: int = cfg.VISION_MAX_CHANNELS_PER_RUN,
                           force: bool = False) -> dict[str, dict]:
    """
    Met en cache les profils Vision JSON pour les chaînes pas encore analysées
    et vectorise leurs champs (vision_niche_vec, vision_format_vec) localement.
    """
    # 1) Si une fiche Vision existe en cache mais pas ses vecteurs dérivés, on les calcule gratuitement
    for ch in channels:
        cid = ch["channel_id"]
        row = cached.get(cid)
        if row and row.get("vision_profile") and (not row.get("vision_niche_vec") or not row.get("vision_format_vec")):
            nv, fv = embedder.encode_vision_profile(row["vision_profile"])
            update_vecs_fn(cid, nv, fv)
            row["vision_niche_vec"] = nv
            row["vision_format_vec"] = fv

    if not config:
        print("  Couche 2 (Vision LLM) : aucune clé configurée (GEMINI_API_KEY / VISION_API_KEY / OPENROUTER_API_KEY). "
              "Mode 100 % local (Couche 1).")
        return cached

    todo = []
    for ch in channels:
        cid = ch["channel_id"]
        row = cached.get(cid)
        if not force and row and row.get("vision_profile"):
            continue
        todo.append(ch)

    if not todo:
        print(f"  Couche 2 (Vision LLM) : {len(channels)}/{len(channels)} chaînes déjà profilées en cache.")
        return cached

    batch = todo[:max_new]
    print(f"  Couche 2 (Vision LLM via {config['provider']} / {config['model']}) : "
          f"analyse de {len(batch)} chaîne(s) ({len(todo) - len(batch)} restante(s) pour les prochains passages)...")

    ok = 0
    for i, ch in enumerate(batch, 1):
        cid = ch["channel_id"]
        name = ch.get("channel_title") or cid
        profile = profile_channel_vision(ch, config)
        if not profile:
            print(f"    [{i}/{len(batch)}] {name[:38]:<38} -> ignorée (fallback local)")
            continue
        nv, fv = embedder.encode_vision_profile(profile)
        vhash = compute_vision_hash(ch, config["model"])
        save_vision_fn(cid, vhash, config["model"], profile, nv, fv)
        entry = dict(cached.get(cid) or {"channel_id": cid})
        entry.update({
            "vision_profile": profile,
            "vision_niche_vec": nv,
            "vision_format_vec": fv,
            "vision_model": config["model"],
            "vision_hash": vhash,
        })
        cached[cid] = entry
        ok += 1
        print(f"    [{i}/{len(batch)}] {name[:38]:<38} -> {profile['niche']} | {profile['format']}")
        if i < len(batch) and cfg.LLM_DELAY_SECONDS > 0:
            time.sleep(cfg.LLM_DELAY_SECONDS)

    print(f"  Couche 2 terminée : {ok}/{len(batch)} fiches Vision enregistrées.")
    return cached


# ---------------------------------------------------------------------------
# Couche 3 : Nommage, recette et détection d'intrus (1 seul appel par groupe)
# ---------------------------------------------------------------------------

_CLUSTER_PROMPTS = {
    "niche_format": "Direct competitors sharing the same NICHE and VIDEO/THUMBNAIL FORMAT (possibly across different languages).",
    "format_only": "Channels sharing a TRANSPOSABLE VIDEO/THUMBNAIL FORMAT even if their topics differ.",
    "niche_only": "Channels covering the same NICHE/TOPIC even if their visual formats differ.",
}


def name_and_audit_cluster(mode: str, members: list[dict], config: dict) -> dict | None:
    """
    Reçoit la liste des chaînes d'un groupe et retourne un nom clair en français,
    la formule de titre, le style de miniature et d'éventuels intrus.
    """
    if not config or len(members) < 2:
        return None

    lines = []
    for m in members[:18]:
        vp = m.get("vision_profile") or {}
        top_t = [t["title"] for t in (m.get("top_titles") or [])[:4] if t.get("title")]
        parts = [
            f"- id={m['channel_id']} | lang={m.get('detected_language') or '?'} | title=\"{m.get('channel_title') or ''}\"",
        ]
        if vp:
            parts.append(
                f"  niche={vp.get('niche', '')} / {vp.get('sub_niche', '')} | "
                f"format={vp.get('format', '')} | style={vp.get('visual_style', '')}"
            )
        if top_t:
            parts.append("  videos: " + " ; ".join(top_t))
        lines.append("\n".join(parts))

    mode_desc = _CLUSTER_PROMPTS.get(mode, _CLUSTER_PROMPTS["niche_format"])
    system = (
        "You are an expert in multi-language faceless YouTube niches. "
        "You are given an automatically grouped cluster of YouTube channels. "
        f"Goal of this clustering: {mode_desc}\n\n"
        "Respond ONLY with a valid JSON object IN ENGLISH with these exact keys:\n"
        "{\n"
        '  "name": "Short, clear, and specific niche/format name (3 to 7 words, e.g. Military History & Animated Maps)",\n'
        '  "niche_label": "Main niche in 2 to 4 words",\n'
        '  "format_label": "Video/visual format in 2 to 5 words",\n'
        '  "summary": "1 to 2 sentences explaining why these channels compete and what drives their strength.",\n'
        '  "title_formula": "Reusable winning title formula (e.g. How [X] Really [Y] in [timeframe])",\n'
        '  "thumbnail_style": "Common thumbnail formula in 1 sentence",\n'
        '  "outliers": [{"channel_id": "...", "reason": "short reason in English"}]\n'
        "}\n"
        "If no channel looks like an obvious outlier, return \"outliers\": []."
    )
    user = "Channels in this group:\n" + "\n".join(lines)
    raw = call_chat_json(
        config,
        [{"role": "system", "content": system}, {"role": "user", "content": user}],
        max_tokens=1200,
        temperature=0.15,
    )
    if not raw or not str(raw.get("name") or "").strip():
        return None

    valid_ids = {m["channel_id"] for m in members}
    outliers = []
    for o in (raw.get("outliers") or []):
        if isinstance(o, dict) and o.get("channel_id") in valid_ids:
            outliers.append({
                "channel_id": o["channel_id"],
                "reason": str(o.get("reason") or "Semble éloignée du groupe").strip()[:160],
            })

    return {
        "name": str(raw.get("name")).strip()[:100],
        "niche_label": str(raw.get("niche_label") or "").strip()[:80],
        "format_label": str(raw.get("format_label") or "").strip()[:100],
        "summary": str(raw.get("summary") or "").strip()[:360],
        "title_formula": str(raw.get("title_formula") or "").strip()[:200],
        "thumbnail_style": str(raw.get("thumbnail_style") or "").strip()[:240],
        "outliers": outliers,
    }
