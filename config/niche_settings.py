"""
Réglages du regroupement multi-langues des chaînes par niche et format (pipeline A + B + C).

Couche 1 (locale, 0 €, zéro API) :
  - Embeddings multilingues des titres (en, es, fr, de, ru)
  - Embeddings visuels des miniatures (CLIP / SigLIP)

Couche 2 (LLM Vision sur planche-contact, cache permanent) :
  - Fiche JSON structurée en anglais (niche, sub_niche, format, visual_style, ...)
  - Fournisseur neutre compatible OpenAI via variables d'environnement :
      VISION_API_KEY / VISION_API_BASE / VISION_MODEL
    (ou détection automatique de GEMINI_API_KEY / OPENROUTER_API_KEY)
  - Si aucune clé n'est fournie ou en cas d'erreur, fallback propre sur la Couche 1.

Couche 3 (clustering multi-vues + nommage & contrôle intrus par groupe) :
  - 3 modes : niche_format (principal), format_only (transposable), niche_only (sujet pur)
  - 1 seul appel LLM par groupe pour le nommer, extraire la recette et repérer d'éventuels intrus.
"""

# ---------- Périmètre des chaînes à regrouper ----------

WINDOW_DAYS = 30                  # chaînes découvertes dans les 30 derniers jours (1 mois)
STATUS_FILTER = "PROVEN"          # "PROVEN" | "WATCHLIST" | "ALL"
LANGUAGES = ("en", "es", "fr", "de", "ru")

MAX_TITLES_PER_CHANNEL = 10       # titres forts utilisés pour l'empreinte texte
MAX_THUMBNAILS_PER_CHANNEL = 6    # miniatures téléchargées (hqdefault.jpg) pour CLIP/SigLIP
CONTACT_SHEET_MAX_THUMBS = 6      # nombre max de miniatures assemblées dans la planche-contact Vision
CONTACT_SHEET_COLS = 3            # grille 3x2 (ou 2x2 si <= 4 miniatures)
CONTACT_SHEET_TILE_W = 426        # largeur d'une vignette dans la grille (total ~1278x480)
CONTACT_SHEET_TILE_H = 240
CONTACT_SHEET_JPEG_QUALITY = 85

# ---------- Modèles locaux (Couche 1) ----------

TEXT_MODEL_NAME = "intfloat/multilingual-e5-small"
VISION_EMBED_MODEL_NAME = "openai/clip-vit-base-patch32"
HF_CACHE_SUBDIR = "models/hf_cache"   # mis en cache par GitHub Actions

# ---------- Téléchargement des miniatures ----------

THUMBNAIL_URL = "https://i.ytimg.com/vi/{video_id}/hqdefault.jpg"
DOWNLOAD_TIMEOUT = 10
DOWNLOAD_WORKERS = 6

# ---------- API Vision & Naming (Couche 2 & 3 — compatible OpenAI) ----------

GEMINI_OPENAI_BASE = "https://generativelanguage.googleapis.com/v1beta/openai/"
GEMINI_DEFAULT_MODEL = "gemini-3.1-flash-lite"

OPENROUTER_OPENAI_BASE = "https://openrouter.ai/api/v1"
OPENROUTER_DEFAULT_MODEL = "google/gemini-2.0-flash-exp:free"

LLM_TIMEOUT = 60
LLM_MAX_RETRIES = 2
LLM_DELAY_SECONDS = 1.0           # pause douce entre appels (respect des quotas gratuits)
VISION_MAX_CHANNELS_PER_RUN = 60  # garde-fou quotidien pour rester dans le quota gratuit

# ---------- Modes de clustering (poids + seuil de similarité cosinus) ----------
# Pour chaque mode, les poids sont renormalisés automatiquement si la Couche 2 (vision JSON)
# manque sur une paire de chaînes : le clustering fonctionne même à 100 % en local.

CLUSTERING_MODES = {
    "niche_format": {
        "label": "Niche + Format",
        "description": "Concurrents directs : même sujet ET même style de vidéo/miniature.",
        "weights": {
            "title": 0.30,
            "thumb": 0.25,
            "vision_niche": 0.25,
            "vision_format": 0.20,
        },
        "threshold": 0.72,          # similarité cosinus minimale moyenne pour fusionner 2 groupes
        "threshold_local_only": 0.70,  # seuil quand aucune fiche Vision n'est disponible
    },
    "format_only": {
        "label": "Niches",
        "description": "Même format de miniature et narration, quel que soit le sujet.",
        "weights": {
            "title": 0.00,
            "thumb": 0.55,
            "vision_niche": 0.00,
            "vision_format": 0.45,
        },
        "threshold": 0.76,
        "threshold_local_only": 0.79,
    },
    "niche_only": {
        "label": "Sujets purs",
        "description": "Même niche/thématique, même avec des styles visuels différents.",
        "weights": {
            "title": 0.50,
            "thumb": 0.05,
            "vision_niche": 0.45,
            "vision_format": 0.00,
        },
        "threshold": 0.77,
        "threshold_local_only": 0.76,
    },
}

MIN_CLUSTER_SIZE = 2              # en dessous -> rangé dans "Isolées"

# ---------- Pondération du score d'opportunité (0 à 100) ----------

OPP_MAX_CHANNELS = 6              # à partir de 6 chaînes fraîches, composante "validation" au max
OPP_MAX_STRONG_VIEWS = 3_000_000  # à partir de 3 M vues fortes cumulées, composante "traction" au max
