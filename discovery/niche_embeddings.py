"""
Couche 1 — Empreintes vectorielles locales (0 €, aucune clé API, zéro quota YouTube).

Pour chaque chaîne :
  - title_vec : embedding multilingue pondéré par log(vues) de ses meilleurs titres
                (en, es, fr, de, ru projetés dans le même espace sémantique).
  - thumb_vec : embedding visuel moyen (CLIP / SigLIP) de ses 3 à 6 meilleures miniatures.

Fournit aussi l'encodage des fiches Vision JSON (Couche 2) en deux vecteurs distincts :
  - vision_niche_vec  (niche + sub_niche)
  - vision_format_vec (format + visual_style + title_pattern + thumbnail_text_style)
"""

import hashlib
import io
import math
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np
import requests
from PIL import Image

from config import niche_settings as cfg

ROOT_DIR = Path(__file__).resolve().parent.parent
CACHE_DIR = ROOT_DIR / cfg.HF_CACHE_SUBDIR


def _l2_normalize(vec: np.ndarray) -> np.ndarray:
    norm = float(np.linalg.norm(vec))
    if norm <= 1e-12:
        return vec
    return vec / norm


def compute_content_hash(channel: dict) -> str:
    """Empreinte légère : si ni les titres, ni les miniatures, ni les modèles ne changent, on réutilise le cache."""
    titles = [t["title"] for t in (channel.get("top_titles") or [])]
    thumbs = list(channel.get("thumb_video_ids") or [])
    payload = "|".join([
        cfg.TEXT_MODEL_NAME,
        cfg.VISION_EMBED_MODEL_NAME,
        "||".join(titles),
        ",".join(thumbs),
    ])
    return hashlib.sha1(payload.encode("utf-8")).hexdigest()


def download_thumbnail_image(video_id: str) -> Image.Image | None:
    """Télécharge une miniature YouTube publique (hqdefault.jpg) en image PIL RGB."""
    if not video_id:
        return None
    url = cfg.THUMBNAIL_URL.format(video_id=video_id)
    try:
        resp = requests.get(url, timeout=cfg.DOWNLOAD_TIMEOUT)
        if resp.status_code != 200 or not resp.content:
            return None
        img = Image.open(io.BytesIO(resp.content)).convert("RGB")
        # Ignore les miniatures grises vides ("vidéo supprimée" : 120x90)
        if img.width < 200 or img.height < 120:
            return None
        return img
    except Exception:
        return None


def download_thumbnails(video_ids: list[str], max_thumbs: int = cfg.MAX_THUMBNAILS_PER_CHANNEL) -> list[Image.Image]:
    """Télécharge jusqu'à max_thumbs miniatures en parallèle."""
    ids = [v for v in (video_ids or []) if v][:max_thumbs]
    if not ids:
        return []
    with ThreadPoolExecutor(max_workers=min(cfg.DOWNLOAD_WORKERS, len(ids))) as ex:
        results = list(ex.map(download_thumbnail_image, ids))
    return [img for img in results if img is not None]


def vision_profile_texts(profile: dict | None) -> tuple[str, str]:
    """Extrait deux textes propres depuis la fiche JSON de la Couche 2 (sujet vs format)."""
    if not isinstance(profile, dict):
        return "", ""
    niche_parts = [str(profile.get(k) or "").strip() for k in ("niche", "sub_niche")]
    format_parts = [
        str(profile.get(k) or "").strip()
        for k in ("format", "visual_style", "title_pattern", "thumbnail_text_style")
    ]
    niche_text = " | ".join(p for p in niche_parts if p)
    format_text = " | ".join(p for p in format_parts if p)
    return niche_text, format_text


class LocalEmbedder:
    """Charge les modèles locaux à la demande et garde tout dans models/hf_cache."""

    def __init__(self, text_model_name: str = cfg.TEXT_MODEL_NAME,
                 vision_model_name: str = cfg.VISION_EMBED_MODEL_NAME):
        self.text_model_name = text_model_name
        self.vision_model_name = vision_model_name
        self._text_model = None
        self._vision_model = None
        self._vision_processor = None
        self._device = "cpu"
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        os.environ.setdefault("HF_HOME", str(CACHE_DIR))

    def _ensure_text_model(self):
        if self._text_model is not None:
            return
        try:
            from sentence_transformers import SentenceTransformer
        except ImportError as e:
            raise SystemExit(
                "Dépendance manquante pour la Couche 1 : pip install -r requirements-clustering.txt"
            ) from e
        print(f"  Chargement modèle texte multilingue : {self.text_model_name}...")
        self._text_model = SentenceTransformer(
            self.text_model_name,
            cache_folder=str(CACHE_DIR),
            device=self._device,
        )

    def _ensure_vision_model(self):
        if self._vision_model is not None:
            return
        try:
            import torch
            from transformers import AutoModel, AutoProcessor
        except ImportError as e:
            raise SystemExit(
                "Dépendance manquante pour la Couche 1 : pip install -r requirements-clustering.txt"
            ) from e
        self._device = "cuda" if torch.cuda.is_available() else "cpu"
        print(f"  Chargement modèle vision local : {self.vision_model_name} ({self._device})...")
        self._vision_processor = AutoProcessor.from_pretrained(
            self.vision_model_name, cache_dir=str(CACHE_DIR)
        )
        self._vision_model = AutoModel.from_pretrained(
            self.vision_model_name, cache_dir=str(CACHE_DIR)
        ).to(self._device)
        self._vision_model.eval()

    def encode_texts(self, texts: list[str]) -> np.ndarray:
        """Encode une liste de textes en vecteurs unitaires."""
        if not texts:
            return np.zeros((0, 0), dtype=np.float32)
        self._ensure_text_model()
        prefix = "passage: " if "e5" in self.text_model_name.lower() else ""
        prepared = [prefix + t for t in texts]
        vecs = self._text_model.encode(prepared, normalize_embeddings=True, show_progress_bar=False)
        return np.asarray(vecs, dtype=np.float32)

    def encode_weighted_titles(self, titles: list[dict]) -> tuple[list[float] | None, int]:
        """Vecteur moyen pondéré par log(vues) des titres d'une chaîne."""
        clean = [t for t in (titles or []) if (t.get("title") or "").strip()]
        if not clean:
            return None, 0
        texts = [t["title"].strip() for t in clean]
        weights = np.asarray(
            [1.0 + math.log1p(max(0, int(t.get("views") or 0))) / 10.0 for t in clean],
            dtype=np.float32,
        )
        vecs = self.encode_texts(texts)
        avg = np.average(vecs, axis=0, weights=weights)
        avg = _l2_normalize(avg)
        return avg.astype(float).tolist(), len(clean)

    def encode_images(self, images: list[Image.Image]) -> tuple[list[float] | None, int]:
        """Vecteur visuel moyen normalisé de 1 à N miniatures."""
        if not images:
            return None, 0
        self._ensure_vision_model()
        import torch

        inputs = self._vision_processor(images=images, return_tensors="pt")
        inputs = {k: v.to(self._device) for k, v in inputs.items()}
        with torch.no_grad():
            if hasattr(self._vision_model, "get_image_features"):
                feats = self._vision_model.get_image_features(**inputs)
            else:
                feats = self._vision_model(**inputs)
            if not isinstance(feats, torch.Tensor):
                feats = getattr(feats, "image_embeds", None) or getattr(feats, "pooler_output")
            feats = feats / feats.norm(dim=-1, keepdim=True).clamp(min=1e-12)
            mean_vec = feats.mean(dim=0).cpu().numpy()
        mean_vec = _l2_normalize(mean_vec)
        return mean_vec.astype(float).tolist(), len(images)

    def encode_vision_profile(self, profile: dict | None) -> tuple[list[float] | None, list[float] | None]:
        """Vectorise les champs structurés de la Couche 2 (sujet vs format)."""
        niche_text, format_text = vision_profile_texts(profile)
        niche_vec = None
        format_vec = None
        if niche_text:
            niche_vec = _l2_normalize(self.encode_texts([niche_text])[0]).astype(float).tolist()
        if format_text:
            format_vec = _l2_normalize(self.encode_texts([format_text])[0]).astype(float).tolist()
        return niche_vec, format_vec


def ensure_layer1_embeddings(channels: list[dict], cached: dict[str, dict],
                             embedder: LocalEmbedder, save_fn,
                             force: bool = False) -> dict[str, dict]:
    """
    Calcule et sauvegarde les vecteurs locaux manquants ou périmés.
    Retourne le dictionnaire `cached` mis à jour.
    """
    to_compute = []
    for ch in channels:
        cid = ch["channel_id"]
        h = compute_content_hash(ch)
        row = cached.get(cid)
        if (not force and row and row.get("content_hash") == h
                and row.get("title_vec") and row.get("thumb_vec")):
            continue
        to_compute.append((ch, h))

    if not to_compute:
        print(f"  Couche 1 : {len(channels)}/{len(channels)} chaînes déjà en cache.")
        return cached

    print(f"  Couche 1 : calcul local pour {len(to_compute)} chaîne(s) ({len(channels) - len(to_compute)} en cache)...")
    for i, (ch, content_hash) in enumerate(to_compute, 1):
        cid = ch["channel_id"]
        name = ch.get("channel_title") or cid
        title_vec, n_titles = embedder.encode_weighted_titles(ch.get("top_titles") or [])
        imgs = download_thumbnails(ch.get("thumb_video_ids") or [], cfg.MAX_THUMBNAILS_PER_CHANNEL)
        thumb_vec, n_thumbs = embedder.encode_images(imgs)

        save_fn(
            channel_id=cid,
            content_hash=content_hash,
            text_model=embedder.text_model_name,
            vision_embed_model=embedder.vision_model_name,
            title_vec=title_vec,
            thumb_vec=thumb_vec,
            titles_used=n_titles,
            thumbs_used=n_thumbs,
        )
        entry = dict(cached.get(cid) or {"channel_id": cid})
        entry.update({
            "content_hash": content_hash,
            "text_model": embedder.text_model_name,
            "vision_embed_model": embedder.vision_model_name,
            "title_vec": title_vec,
            "thumb_vec": thumb_vec,
            "titles_used": n_titles,
            "thumbs_used": n_thumbs,
        })
        cached[cid] = entry
        print(f"    [{i}/{len(to_compute)}] {name[:42]:<42} | {n_titles} titres, {n_thumbs} miniat.")
    return cached
