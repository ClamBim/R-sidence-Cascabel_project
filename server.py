"""
server.py — Serveur Flask de floutage IA pour la Plateforme MMS
============================================================
Autrice : EL FADILI Amal

Démarre un serveur HTTP local (port 5000) exposant :
  1. La plateforme MMS complète (fichiers statiques : index.html, app.js…)
     → accessible via http://localhost:5000/
  2. Une API REST de floutage YOLO (personnes + bas de caméra)

En servant la plateforme depuis Flask (http://) plutôt que file://,
on élimine totalement les blocages CORS du navigateur.

Architecture asynchrone :
  • Les requêtes HTTP sont reçues en parallèle (Flask threaded)
  • L'inférence YOLO est protégée par un verrou (non thread-safe)
    → file d'attente implicite sur le GPU/CPU
  • Le client JS envoie N images en parallèle (pool de concurrence)
    et les résultats arrivent au fur et à mesure

Endpoints API :
  GET  /health           → vérification que le serveur est actif
  POST /blur             → floutage synchrone d'une image
  POST /blur-async       → soumission d'un job asynchrone
  GET  /status/<job_id>  → état du job (pending | done | error)
  GET  /result/<job_id>  → récupération de l'image floutée
  POST /generate-nav     → JSON de navigation (format MMS classique)
  POST /generate-dvv     → JSON DVV multi-CSV + DXF (DVV_multicsv.py)

Endpoints statiques :
  GET  /                 → index.html (plateforme MMS)
  GET  /<fichier>        → tout autre fichier statique (JS, CSS, assets…)

Usage :
  python server.py
  → Plateforme accessible sur http://localhost:5000/
"""

import io
import json
import os
import threading
import uuid

from flask import Flask, jsonify, request, send_file, send_from_directory
from flask_cors import CORS

from blur_core import blur_image_bytes
from nav_generator import build_navigation_json
from DVV_multicsv import run_dvv_pipeline

# ──────────────────────────────────────────────────────────────
# Configuration
# ──────────────────────────────────────────────────────────────

PORT       = 5000
MODEL_PATH = os.path.join(os.path.dirname(__file__), "yolo11n-seg.pt")

# Dossier contenant index.html, app.js, upload.js, style.css, etc.
STATIC_DIR = os.path.dirname(os.path.abspath(__file__))

app = Flask(__name__)
CORS(app, origins="*")   # Autorise les requêtes depuis le navigateur local

# ──────────────────────────────────────────────────────────────
# Stockage des jobs asynchrones (mémoire vive)
# Structure : { job_id → { status, result, error, people_count, filename } }
# ──────────────────────────────────────────────────────────────

_jobs: dict[str, dict] = {}
_jobs_lock = threading.Lock()


# ──────────────────────────────────────────────────────────────
# Fichiers statiques — Plateforme MMS
#
# Sert index.html et tous les assets (JS, CSS, images de la UI…)
# depuis le même dossier que server.py.
# Cela permet d'accéder à la plateforme via http://localhost:5000/
# au lieu de file://, ce qui élimine tous les problèmes CORS.
# ──────────────────────────────────────────────────────────────

@app.route("/")
def serve_index():
    return send_from_directory(STATIC_DIR, "index.html")


@app.route("/<path:filename>", methods=["GET"])
def serve_static(filename):
    # Les routes API spécifiques (/health, /blur, /blur-async…) ont
    # priorité sur cette route générique car elles ont plus de segments
    # statiques (Werkzeug classe les routes par spécificité décroissante).
    return send_from_directory(STATIC_DIR, filename)


# ──────────────────────────────────────────────────────────────
# GET /health  — vérification de disponibilité
# ──────────────────────────────────────────────────────────────

@app.route("/health", methods=["GET"])
def health():
    return jsonify({"status": "ok", "model": MODEL_PATH})


# ──────────────────────────────────────────────────────────────
# POST /blur  — floutage synchrone (résultat immédiat)
#
# Corps : multipart/form-data
#   image   → fichier image (JPEG / PNG)
#
# Réponse :
#   200  image floutée (JPEG / PNG)
#        Header X-People-Count : nombre de personnes détectées
#   400  champ "image" manquant
#   500  erreur de traitement
# ──────────────────────────────────────────────────────────────

@app.route("/blur", methods=["POST"])
def blur_sync():
    if "image" not in request.files:
        return jsonify({"error": 'Champ "image" manquant dans la requête'}), 400

    file         = request.files["image"]
    image_bytes  = file.read()
    filename     = file.filename or "image.jpg"

    try:
        blurred_bytes, people_count = blur_image_bytes(image_bytes, filename, MODEL_PATH)
    except Exception as exc:
        return jsonify({"error": str(exc)}), 500

    ext  = os.path.splitext(filename)[1].lower()
    mime = "image/png" if ext == ".png" else "image/jpeg"

    response = send_file(
        io.BytesIO(blurred_bytes),
        mimetype=mime,
        as_attachment=False,
        download_name=filename,
    )
    response.headers["X-People-Count"] = str(people_count)
    response.headers["X-Filename"]     = filename
    return response


# ──────────────────────────────────────────────────────────────
# POST /blur-async  — soumission d'un job asynchrone
#
# Corps : multipart/form-data
#   image   → fichier image
#
# Réponse 202 :
#   { "job_id": "...", "status": "pending" }
# ──────────────────────────────────────────────────────────────

@app.route("/blur-async", methods=["POST"])
def blur_async():
    if "image" not in request.files:
        return jsonify({"error": 'Champ "image" manquant'}), 400

    file        = request.files["image"]
    image_bytes = file.read()          # lire avant de quitter le contexte de requête
    filename    = file.filename or "image.jpg"
    job_id      = str(uuid.uuid4())

    with _jobs_lock:
        _jobs[job_id] = {
            "status":       "pending",
            "result":       None,
            "error":        None,
            "people_count": 0,
            "filename":     filename,
        }

    def worker():
        try:
            blurred_bytes, people_count = blur_image_bytes(
                image_bytes, filename, MODEL_PATH
            )
            with _jobs_lock:
                _jobs[job_id]["status"]       = "done"
                _jobs[job_id]["result"]       = blurred_bytes
                _jobs[job_id]["people_count"] = people_count
        except Exception as exc:
            with _jobs_lock:
                _jobs[job_id]["status"] = "error"
                _jobs[job_id]["error"]  = str(exc)

    threading.Thread(target=worker, daemon=True).start()

    return jsonify({"job_id": job_id, "status": "pending"}), 202


# ──────────────────────────────────────────────────────────────
# GET /status/<job_id>  — état d'un job asynchrone
#
# Réponse 200 :
#   { "status": "pending"|"done"|"error",
#     "people_count": N,
#     "error": "..." }
# ──────────────────────────────────────────────────────────────

@app.route("/status/<job_id>", methods=["GET"])
def job_status(job_id: str):
    with _jobs_lock:
        job = _jobs.get(job_id)
    if not job:
        return jsonify({"error": "Job introuvable"}), 404
    return jsonify({
        "status":       job["status"],
        "people_count": job.get("people_count", 0),
        "error":        job.get("error"),
    })


# ──────────────────────────────────────────────────────────────
# POST /generate-nav  — génération du JSON de navigation spatiale
#
# Analyse les CSV de trajectoire + plans DXF facultatifs et génère
# un JSON de navigation compatible avec la Plateforme MMS :
#   • hotspots entre panoramas voisins (KDTree spatial)
#   • séparation par étage (seuils d'altitude)
#   • évitement d'obstacles via plans DXF
#   • diversité directionnelle des liens (secteurs angulaires)
#
# Corps : multipart/form-data
#   csv_files[]      → un ou plusieurs fichiers CSV de trajectoire
#   csv_format       → 'viametris' | 'ms50'  (défaut: viametris)
#   max_distance     → float en mètres        (défaut: 5.0)
#   min_hotspots     → int                    (défaut: 2)
#   max_hotspots     → int                    (défaut: 4)
#   floor_altitudes  → JSON array de floats   (ex: "[0, 3.5, 7.0]")
#   building_name    → string                 (optionnel)
#   use_dxf          → 'true'|'false'         (défaut: false)
#   dxf_floor_0      → fichier DXF pour étage 0 (optionnel)
#   dxf_floor_1      → fichier DXF pour étage 1 (optionnel)
#   ...
#
# Réponse 200 :
#   { "panoramas": [...], "meta": { total, total_links, floors, ... } }
# ──────────────────────────────────────────────────────────────

@app.route("/generate-nav", methods=["POST"])
def generate_nav():
    import tempfile

    # ── Récupérer les CSV ─────────────────────────────────────
    csv_files = request.files.getlist("csv_files[]")
    if not csv_files:
        single = request.files.get("csv_files")
        csv_files = [single] if single else []
    if not csv_files:
        return jsonify({"error": "Aucun fichier CSV fourni (champ csv_files[])"}), 400

    # ── Paramètres ───────────────────────────────────────────
    csv_format   = request.form.get("csv_format",   "viametris").strip().lower()
    max_distance = float(request.form.get("max_distance",  5.0))
    min_hotspots = int(request.form.get("min_hotspots",    2))
    max_hotspots = int(request.form.get("max_hotspots",    4))
    building     = request.form.get("building_name", None) or None
    use_dxf      = request.form.get("use_dxf", "false").lower() == "true"

    floor_altitudes_raw = request.form.get("floor_altitudes", "[]")
    try:
        floor_altitudes = json.loads(floor_altitudes_raw)
        floor_altitudes = [float(a) for a in floor_altitudes]
    except Exception:
        floor_altitudes = []

    # ── Sauvegarder les fichiers temporaires ─────────────────
    tmp_dir   = tempfile.mkdtemp(prefix="nav_")
    csv_paths = []

    try:
        for f in csv_files:
            safe_name = os.path.basename(f.filename or "traj.csv")
            tmp_path  = os.path.join(tmp_dir, safe_name)
            f.save(tmp_path)
            csv_paths.append(tmp_path)

        # DXF par étage (clés : dxf_floor_0, dxf_floor_1, …)
        floor_dxf = {}
        for key in request.files:
            if key.startswith("dxf_floor_"):
                try:
                    floor_idx = int(key.replace("dxf_floor_", ""))
                    dxf_f     = request.files[key]
                    dxf_name  = os.path.basename(dxf_f.filename or f"floor_{floor_idx}.dxf")
                    dxf_path  = os.path.join(tmp_dir, dxf_name)
                    dxf_f.save(dxf_path)
                    floor_dxf[floor_idx] = dxf_path
                except (ValueError, Exception):
                    pass

        # ── Génération ───────────────────────────────────────
        result = build_navigation_json(
            csv_paths       = csv_paths,
            csv_format      = csv_format,
            floor_altitudes = floor_altitudes,
            floor_dxf       = floor_dxf if floor_dxf else None,
            max_distance    = max_distance,
            min_hotspots    = min_hotspots,
            max_hotspots    = max_hotspots,
            building_name   = building,
            use_dxf         = use_dxf and bool(floor_dxf),
        )
        return jsonify(result)

    except Exception as exc:
        return jsonify({"error": str(exc)}), 500

    finally:
        import shutil
        shutil.rmtree(tmp_dir, ignore_errors=True)


# ──────────────────────────────────────────────────────────────
# POST /generate-dvv  — pipeline DVV complet (DVV_multicsv.py)
#
# Multi-CSV + plans DXF optionnels  →  JSON schéma DVV :
#   { "scenes": [...], "floors": [...], "settings": {...} }
#
# Algorithmes :
#   • Lambert CC → WGS84          (géodésie, Newton-Raphson)
#   • Point-in-Polygon            (contours DXF → étage)
#   • Altitude fallback           (seuils Z si pas de DXF)
#   • KD-Tree + Haversine         (voisinage spatial O(n log n))
#   • Azimut → yaw relatif + pitch (orientation hotspots Pannellum)
#   • Diversité angulaire 8×45°   (répartition 360° des liens)
#   • STRtree murs DXF            (évitement obstacles O(log m))
#
# Corps : multipart/form-data
#   csv_files[]      → un ou plusieurs fichiers CSV de trajectoire
#   txt_floor_0      → fichier TXT PointCab pour étage 0 (optionnel)
#   txt_floor_1      → fichier TXT PointCab pour étage 1 (optionnel)
#   ...  (OU)
#   dxf_floor_0      → fichier DXF pour étage 0 (optionnel, rétrocompat.)
#   dxf_floor_1      → fichier DXF pour étage 1 (optionnel, rétrocompat.)
#   ...
#   floor_altitudes  → JSON array de floats   (ex: "[42.0, 46.5]")
#   csv_format       → 'auto'|'viametris'|'ms50'|'generic'  (défaut: auto)
#   max_distance     → float en mètres        (défaut: 5.0)
#   cross_floor_dist → float en mètres        (défaut: 8.0)
#   min_hotspots     → int                    (défaut: 2)
#   max_hotspots     → int                    (défaut: 4)
#   building_name    → string                 (optionnel)
#   use_dxf_walls    → 'true'|'false'         (défaut: true)
#
# Réponse 200 :
#   { "scenes": [...], "floors": [...], "settings": {...} }
# ──────────────────────────────────────────────────────────────

@app.route("/generate-dvv", methods=["POST"])
def generate_dvv():
    import tempfile
    import shutil

    # ── Récupérer les CSV ─────────────────────────────────────
    csv_files = request.files.getlist("csv_files[]")
    if not csv_files:
        single    = request.files.get("csv_files")
        csv_files = [single] if single else []
    if not csv_files:
        return jsonify({"error": "Aucun fichier CSV fourni (champ csv_files[])"}), 400

    # ── Paramètres ───────────────────────────────────────────
    csv_format       = request.form.get("csv_format",       "auto").strip().lower()
    max_distance     = float(request.form.get("max_distance",     5.0))
    cross_floor_dist = float(request.form.get("cross_floor_dist", 8.0))
    min_hotspots     = int(request.form.get("min_hotspots",       2))
    max_hotspots     = int(request.form.get("max_hotspots",       4))
    building         = request.form.get("building_name", None) or None
    use_dxf_walls    = request.form.get("use_dxf_walls", "true").lower() == "true"

    floor_altitudes_raw = request.form.get("floor_altitudes", "[]")
    try:
        floor_altitudes = [float(a) for a in json.loads(floor_altitudes_raw)]
    except Exception:
        floor_altitudes = []

    # ── Sauvegarder les fichiers temporaires ─────────────────
    tmp_dir   = tempfile.mkdtemp(prefix="dvv_")
    csv_paths = []

    try:
        for f in csv_files:
            safe_name = os.path.basename(f.filename or "traj.csv")
            tmp_path  = os.path.join(tmp_dir, safe_name)
            f.save(tmp_path)
            csv_paths.append(tmp_path)

        # Plans PointCab par étage (clés : txt_floor_0, txt_floor_1, …)
        pointcab_txt_paths: dict = {}
        for key in request.files:
            if key.startswith("txt_floor_"):
                try:
                    floor_idx = int(key.replace("txt_floor_", ""))
                    txt_f     = request.files[key]
                    txt_name  = os.path.basename(txt_f.filename or f"floor_{floor_idx}.txt")
                    txt_path  = os.path.join(tmp_dir, txt_name)
                    txt_f.save(txt_path)
                    pointcab_txt_paths[floor_idx] = txt_path
                except (ValueError, Exception):
                    pass

        # Plans DXF par étage (clés : dxf_floor_0, dxf_floor_1, …)  — rétrocompat.
        dxf_floor_paths: dict = {}
        for key in request.files:
            if key.startswith("dxf_floor_"):
                try:
                    floor_idx = int(key.replace("dxf_floor_", ""))
                    dxf_f     = request.files[key]
                    dxf_name  = os.path.basename(dxf_f.filename or f"floor_{floor_idx}.dxf")
                    dxf_path  = os.path.join(tmp_dir, dxf_name)
                    dxf_f.save(dxf_path)
                    dxf_floor_paths[floor_idx] = dxf_path
                except (ValueError, Exception):
                    pass

        # ── Exécution du pipeline DVV_multicsv ───────────────
        result = run_dvv_pipeline(
            csv_paths          = csv_paths,
            dxf_floor_paths    = dxf_floor_paths   or None,
            pointcab_txt_paths = pointcab_txt_paths or None,
            floor_alts         = floor_altitudes,
            csv_format         = csv_format,
            max_distance_m     = max_distance,
            cross_floor_dist   = cross_floor_dist,
            min_hotspots       = min_hotspots,
            max_hotspots       = max_hotspots,
            building_name      = building,
            use_dxf_walls      = use_dxf_walls,
        )
        return jsonify(result)

    except Exception as exc:
        return jsonify({"error": str(exc)}), 500

    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


# ──────────────────────────────────────────────────────────────
# GET /result/<job_id>  — récupération de l'image floutée
#
# Réponse :
#   200  image floutée (JPEG / PNG)  si status == "done"
#   400  job non terminé
#   404  job introuvable
# ──────────────────────────────────────────────────────────────

@app.route("/result/<job_id>", methods=["GET"])
def job_result(job_id: str):
    with _jobs_lock:
        job = _jobs.get(job_id)
    if not job:
        return jsonify({"error": "Job introuvable"}), 404
    if job["status"] != "done":
        return jsonify({"error": f"Job non terminé : {job['status']}"}), 400

    filename = job.get("filename", "image.jpg")
    ext      = os.path.splitext(filename)[1].lower()
    mime     = "image/png" if ext == ".png" else "image/jpeg"

    response = send_file(
        io.BytesIO(job["result"]),
        mimetype=mime,
        download_name=filename,
    )
    response.headers["X-People-Count"] = str(job["people_count"])
    return response


# ──────────────────────────────────────────────────────────────
# POST /chat  — Assistant chatbot MMS (Claude API + fallback KB)
#
# Corps JSON : { "message": "...", "history": [...] }
# Réponse    : { "reply": "..." }
# ──────────────────────────────────────────────────────────────

_SYSTEM_PROMPT = """
<role>
Tu es l'assistant officiel de la Plateforme MMS, développée par CLAM BIM.
Tu aides les utilisateurs à comprendre et utiliser la plateforme de visualisation de panoramas 360° issus de scanners laser mobiles (MMS).
Réponds toujours en français, de façon concise et structurée. Utilise le markdown (gras, listes, code inline).
Ne réponds qu'aux questions relatives à la plateforme. Pour toute autre question, redirige poliment vers les sujets couverts.
</role>

<knowledge_base>

<topic id="chargement">
<titre>Chargement des données</titre>
<contenu>
La plateforme accepte :
- Coordonnées : JSON DVV (`scenes[]`, `linkHotspots`, `floor`, `position.lat/lng/alt`), JSON MMS (`panoramas[]`, `lat/lng`, `hotspots`, `z`), CSV Viametris (`file_name`, `X/Y/Z`, `yaw`, zone CC auto-détectée CC42-CC50), Excel (même structure que CSV)
- Panoramas : fichiers `.jpg` / `.png` nommés comme les identifiants du CSV/JSON
- Plans d'étages : `.txt` PointCab (coordonnées) + `.png` optionnel (image du plan)
- Nuage de points : `.ply`, `.xyz`, `.pts` en coordonnées RGF93/CC43

Étapes : glisser-déposer sur l'écran de démarrage (la plateforme répartit automatiquement les fichiers), puis cliquer sur "Générer".
</contenu>
</topic>

<topic id="navigation">
<titre>Navigation entre panoramas</titre>
<contenu>
- Boutons ← / → dans la barre inférieure du viewer
- Clavier : ← / → pour précédent / suivant
- Minimap : clic sur un marqueur coloré
- Liste latérale gauche : clic sur un panorama
- Globe 3D : clic sur un point
- Hotspots : flèches cliquables dans l'image 360° elle-même
Pour pivoter la vue 360° : clic + glisser, ou deux doigts sur mobile.
</contenu>
</topic>

<topic id="etages">
<titre>Filtrage par niveau / étage</titre>
<contenu>
Couleurs par étage : N0 (RDC) → bleu clair, N1 → vert, N2 → orange, N3 → violet.
Filtrage : boutons de niveau dans la sidebar, ou contrôle de couches (icône en haut à droite de la minimap) pour activer/désactiver chaque étage indépendamment.
L'attribution des étages est automatique selon les altitudes Z des coordonnées.
</contenu>
</topic>

<topic id="minimap">
<titre>Minimap & carte</titre>
<contenu>
La minimap Leaflet est dans le panneau gauche.
- Marqueur bleu = position courante ; marqueurs colorés = panoramas (couleur selon l'étage)
- Clic sur un marqueur → charge ce panorama
- Changer le fond : icône couches → Satellite Esri, Google, IGN, OSM (zoom max 21)
- Plein écran : icône ⛶ en haut à droite de la minimap
</contenu>
</topic>

<topic id="mesures">
<titre>Outils de mesure</titre>
<contenu>
Panneau 📐 en haut à droite du viewer.
Types : Distance (2 clics → mètres), Distance inclinée 3D (toggle dans le panneau).
Les coordonnées GPS + altitude Z donnent des résultats en vraies unités métriques.
Export CSV des mesures disponible via le bouton 💾.
Effacer : bouton 🗑 dans le panneau.
Prérequis pour mesures exactes : nuage de points chargé.
</contenu>
</topic>

<topic id="cesium">
<titre>Globe 3D Cesium</titre>
<contenu>
Bouton "Globe 3D" en haut à droite.
Fonctionnalités : points panoramas colorés par étage, trajectoire MMS orange, cône de vision bleu.
Clic sur un point → charge le panorama correspondant.
Google 3D Tiles (bâtiments photoréalistes) nécessite un token Cesium Ion gratuit (cesium.com).
Modes : Globe 3D, Vue 2D, Vue Columbus (2.5D).
Avec >1000 panoramas, les labels sont masqués pour les performances.
</contenu>
</topic>

<topic id="maplibre">
<titre>Carte 3D MapLibre</titre>
<contenu>
Vue "Carte 3D" : carte vectorielle avec extrusion des bâtiments en 2.5D, marqueurs des panoramas, trajectoire MMS.
Interactions : rotation (clic droit + glisser), zoom (molette), inclinaison (Ctrl + glisser).
Aucune clé API requise — MapLibre GL open-source.
</contenu>
</topic>

<topic id="nuage">
<titre>Nuage de points LiDAR</titre>
<contenu>
Bouton "Nuage de points" en haut.
Formats : `.ply`, `.xyz`, `.pts` en RGF93 / CC43-50.
Navigation : rotation (clic gauche + glisser), zoom (molette), translation (clic droit + glisser).
Rendu via Three.js dans le navigateur, aucun plugin requis.
</contenu>
</topic>

<topic id="floutage">
<titre>Floutage IA des personnes</titre>
<contenu>
Module basé sur YOLO11 pour détecter et flouter automatiquement les personnes (conformité RGPD).
Activation : bouton 🫧 dans les contrôles du viewer panorama.
Un compteur affiche le nombre de personnes détectées.
Traitement en lot disponible via la file d'attente asynchrone.
Prérequis : serveur MMS démarré (server.py / LANCER_PLATEFORME.bat) sur le port 5000.
</contenu>
</topic>

<topic id="hotspots">
<titre>Hotspots & connexions</titre>
<contenu>
Les hotspots sont les flèches de navigation dans le viewer 360°.
Création automatique : l'algorithme calcule les voisins de chaque panorama (distance + alignement angulaire).
Paramètres : distance max (m), min/max hotspots par panorama.
Sur la carte : hotspots personnalisés en flèches jaunes, trajectoire séquentielle en orange.
</contenu>
</topic>

<topic id="raccourcis">
<titre>Raccourcis clavier</titre>
<contenu>
← / →  : panorama précédent / suivant
Espace : auto-rotation
F      : plein écran panorama
+ / -  : zoom minimap
Échap  : fermer les panneaux
Ctrl+F : rechercher un panorama
Dans le viewer 360° : clic + glisser (rotation), molette (zoom), double-clic (centrer).
</contenu>
</topic>

<topic id="export">
<titre>Export des données</titre>
<contenu>
Formats disponibles : JSON MMS, JSON DVV (multi-étages), Pano2VR (Interface_to_Pano2VR), DXF (plans avec positions des panoramas).
Accès : icône ⬇️ dans la barre d'outils ou menu contextuel de la station.
</contenu>
</topic>

<topic id="serveur">
<titre>Démarrage du serveur</titre>
<contenu>
Le serveur Flask local (port 5000) est nécessaire pour le floutage IA, la génération DVV/nav, et le chatbot.
Lancement Windows : double-clic sur LANCER_PLATEFORME.bat.
Lancement manuel : `python server.py`.
URL : http://localhost:5000/
Vérification : indicateur 🟢 sur l'écran d'upload.
Première utilisation : l'installation des dépendances Python (YOLO, OpenCV…) prend 3-5 minutes.
</contenu>
</topic>

<topic id="recherche">
<titre>Recherche de panoramas</titre>
<contenu>
Barre de recherche 🔍 en haut de la sidebar.
Tapez le nom du fichier ou un fragment — la liste se filtre en temps réel.
Entrée ou clic sur un résultat pour naviguer directement vers ce panorama.
Recherche insensible à la casse.
</contenu>
</topic>

</knowledge_base>
""".strip()

# ── Base de connaissances (fallback si API indisponible) ───────
_KB: list[dict] = [
    {
        "keywords": ["charger", "upload", "données", "fichier", "csv", "json", "excel",
                     "importer", "démarrer", "commencer", "lancer"],
        "reply": (
            "**📁 Chargement des données**\n\n"
            "La plateforme accepte : JSON DVV, JSON MMS, CSV Viametris, Excel, panoramas `.jpg`/`.png`, "
            "plans PointCab `.txt`/`.png`, et nuages de points `.ply`/`.xyz`/`.pts`.\n\n"
            "Glissez-déposez vos fichiers sur l'écran de démarrage puis cliquez **Générer**."
        )
    },
    {
        "keywords": ["panorama", "naviguer", "pano", "suivant", "précédent", "hotspot",
                     "flèche", "image 360", "transition"],
        "reply": (
            "**🔭 Navigation**\n\n"
            "Naviguez via les boutons ← / →, les touches clavier, la minimap, la liste latérale, "
            "le globe 3D, ou les hotspots dans l'image 360°."
        )
    },
    {
        "keywords": ["étage", "niveau", "rdc", "n0", "n1", "n2", "filtre", "couleur", "floor"],
        "reply": (
            "**🏢 Filtrage par étage**\n\n"
            "Couleurs : N0 bleu, N1 vert, N2 orange, N3 violet.\n"
            "Filtrez via les boutons de la sidebar ou le contrôle de couches de la minimap."
        )
    },
    {
        "keywords": ["minimap", "carte", "map", "marqueur", "leaflet", "satellite", "osm"],
        "reply": (
            "**🗺️ Minimap**\n\n"
            "Clic sur un marqueur → charge ce panorama. Changez le fond (Satellite, IGN, OSM…) "
            "via l'icône couches. Plein écran via l'icône ⛶."
        )
    },
    {
        "keywords": ["mesure", "distance", "mesurer", "mètre", "annotation", "règle"],
        "reply": (
            "**📐 Mesures**\n\n"
            "Panneau 📐 dans le viewer : distance (2 clics), export CSV 💾, effacer 🗑.\n"
            "Les mesures utilisent les coordonnées GPS + altitude Z réelles."
        )
    },
    {
        "keywords": ["cesium", "globe", "3d", "token", "ion", "tuiles 3d", "bâtiment photoréaliste"],
        "reply": (
            "**🌍 Globe 3D Cesium**\n\n"
            "Cliquez sur un point pour charger le panorama correspondant.\n"
            "Google 3D Tiles nécessite un token Cesium Ion gratuit (cesium.com)."
        )
    },
    {
        "keywords": ["flou", "flouter", "blur", "yolo", "personne", "rgpd", "anonymiser"],
        "reply": (
            "**🫧 Floutage IA**\n\n"
            "Bouton 🫧 dans le viewer. Utilise YOLO11 pour détecter et flouter les personnes.\n"
            "Requiert le serveur MMS démarré (LANCER_PLATEFORME.bat ou `python server.py`)."
        )
    },
    {
        "keywords": ["raccourci", "clavier", "touche", "keyboard", "shortcut"],
        "reply": (
            "**⌨️ Raccourcis clavier**\n\n"
            "`←`/`→` précédent/suivant · `Espace` auto-rotation · `F` plein écran · "
            "`Ctrl+F` recherche · `Échap` fermer les panneaux."
        )
    },
    {
        "keywords": ["serveur", "port", "5000", "flask", "erreur connexion", "bat", "démarrer"],
        "reply": (
            "**🖥️ Démarrage du serveur**\n\n"
            "Double-cliquez sur `LANCER_PLATEFORME.bat` ou lancez `python server.py`.\n"
            "Serveur accessible sur http://localhost:5000/ — indicateur 🟢 sur l'écran d'upload."
        )
    },
    {
        "keywords": ["bonjour", "salut", "aide", "help", "plateforme", "mms", "clam bim",
                     "fonctionnalité", "présentation"],
        "reply": (
            "**👋 Bienvenue sur la Plateforme MMS — CLAM BIM**\n\n"
            "Fonctionnalités : viewer 360° · minimap géoréférencée · filtrage par étage · "
            "mesures · Globe 3D Cesium · Carte 3D MapLibre · nuage de points · floutage IA YOLO11.\n\n"
            "Posez-moi une question ou utilisez les boutons rapides !"
        )
    },
]

_FALLBACK_REPLY = (
    "Je n'ai pas trouvé de réponse précise. 🤔\n\n"
    "Sujets disponibles : chargement des données, navigation, filtrage par étage, "
    "mesures, Globe 3D, floutage IA, raccourcis clavier, serveur.\n\n"
    "Reformulez votre question ou choisissez un sujet dans les boutons rapides !"
)


def _kb_fallback(message: str, history: list) -> str:
    msg_lower = message.lower()
    ctx = msg_lower
    for turn in (history[-4:] if history else []):
        if turn.get("role") == "user":
            ctx += " " + turn.get("content", "").lower()
    best_score, best_reply = 0, None
    for entry in _KB:
        score = sum(1 for kw in entry["keywords"] if kw in ctx)
        if score > best_score:
            best_score, best_reply = score, entry["reply"]
    return best_reply if best_score >= 1 else _FALLBACK_REPLY


def _claude_reply(message: str, history: list) -> str:
    import anthropic
    client = anthropic.Anthropic()
    messages = [
        {"role": h["role"], "content": h["content"]}
        for h in history
        if h.get("role") in ("user", "assistant") and h.get("content")
    ]
    messages.append({"role": "user", "content": message})
    response = client.messages.create(
        model="claude-haiku-4-5-20251001",
        max_tokens=512,
        system=_SYSTEM_PROMPT,
        messages=messages,
    )
    return response.content[0].text


@app.route("/chat", methods=["POST"])
def chat():
    data    = request.get_json(silent=True) or {}
    message = (data.get("message") or "").strip()
    history = data.get("history") or []

    if not message:
        return jsonify({"error": "Champ 'message' manquant"}), 400

    api_key = os.environ.get("ANTHROPIC_API_KEY", "")
    if api_key:
        try:
            reply = _claude_reply(message, history)
            return jsonify({"reply": reply})
        except Exception:
            pass

    return jsonify({"reply": _kb_fallback(message, history)})


# ──────────────────────────────────────────────────────────────
# Démarrage
# ──────────────────────────────────────────────────────────────

# ============================================================
# SECTION NUAGE DE POINTS — PARSING MULTI-FORMAT
# Formats supportés : LAS, LAZ, E57, PLY
# Librairies : laspy[lazrs] | pye57 | plyfile
# Unité : toujours des MÈTRES (scaled_array() pour LAS, cartésien pour E57)
# ============================================================

import tempfile as _tempfile   # import module-level pour toute la section


# ── Parseurs par format ───────────────────────────────────────────────────────

def _parse_las(file_path, max_pts=500_000):
    """LAS / LAZ → (xs, ys, zs, rs, gs, bs, cloud_offset) float32/float64 numpy.

    [Domaine 1] Précision float32 :
      scaled_array() retourne float64. On soustrait l'offset du header LAS
      (x_offset, y_offset, z_offset) AVANT la conversion float32 pour conserver
      une précision centimétrique même en coordonnées géoréférencées (Lambert93,
      UTM, etc. où X ≈ 900 000 m → Float32 ±0,125 m sans offset).

    cloud_offset = (x_offset, y_offset, z_offset) — inclus dans la réponse HTTP
    pour que le client puisse recalculer les coordonnées géo originales.
    """
    import laspy, numpy as np
    las  = laspy.read(file_path)

    # [D1] Récupérer l'offset du header LAS (float64, précision totale)
    cloud_offset = (
        float(las.header.x_offset),
        float(las.header.y_offset),
        float(las.header.z_offset),
    )

    # [D1] Soustraire l'offset EN float64 AVANT la conversion float32
    xs_f64 = las.x.scaled_array()  # float64 = xi * xScale + x_offset
    ys_f64 = las.y.scaled_array()
    zs_f64 = las.z.scaled_array()
    xs = (xs_f64 - cloud_offset[0]).astype(np.float32)   # local ≈ 0–5000 m
    ys = (ys_f64 - cloud_offset[1]).astype(np.float32)
    zs = (zs_f64 - cloud_offset[2]).astype(np.float32)

    step = max(1, len(xs) // max_pts)
    xs, ys, zs = xs[::step], ys[::step], zs[::step]

    rs = gs = bs = None
    try:
        if hasattr(las, "red") and len(las.red) > 0:
            rs = (las.red  [::step].astype(np.float32) / 65535.0)
            gs = (las.green[::step].astype(np.float32) / 65535.0)
            bs = (las.blue [::step].astype(np.float32) / 65535.0)
    except Exception:
        pass
    return xs, ys, zs, rs, gs, bs, cloud_offset


def _parse_e57(file_path, max_pts=500_000):
    """E57 multi-scan → (xs, ys, zs, rs, gs, bs, cloud_offset) float32/float64 numpy.

    [Domaine 1] cloud_offset déduit du minimum des coordonnées (E57 n'a pas
    de header d'offset explicite, on utilise le min du premier scan).
    """
    import pye57, numpy as np
    e57 = pye57.E57(file_path)
    xs_all, ys_all, zs_all = [], [], []
    rs_all, gs_all, bs_all = [], [], []
    all_have_colors = True

    for i in range(e57.scan_count):
        try:
            data = e57.read_scan(i, ignore_missing_fields=True)
            xs_all.append(data["cartesianX"].astype(np.float64))   # [D1] garder float64
            ys_all.append(data["cartesianY"].astype(np.float64))
            zs_all.append(data["cartesianZ"].astype(np.float64))
            if "colorRed" in data:
                r_raw = data["colorRed"].astype(np.float32)
                scale = 255.0 if r_raw.max() > 1.5 else 1.0
                rs_all.append(r_raw / scale)
                gs_all.append(data["colorGreen"].astype(np.float32) / scale)
                bs_all.append(data["colorBlue"].astype(np.float32)  / scale)
            else:
                all_have_colors = False
        except Exception:
            pass

    if not xs_all:
        raise RuntimeError("Aucun scan cartésien (cartesianX/Y/Z) trouvé dans le fichier E57.")

    xs_f64 = np.concatenate(xs_all)
    ys_f64 = np.concatenate(ys_all)
    zs_f64 = np.concatenate(zs_all)

    # [D1] Offset = minimum du nuage (float64 → précision sub-millimétrique)
    cloud_offset = (float(xs_f64.min()), float(ys_f64.min()), float(zs_f64.min()))
    xs = (xs_f64 - cloud_offset[0]).astype(np.float32)
    ys = (ys_f64 - cloud_offset[1]).astype(np.float32)
    zs = (zs_f64 - cloud_offset[2]).astype(np.float32)

    step = max(1, len(xs) // max_pts)
    xs, ys, zs = xs[::step], ys[::step], zs[::step]

    rs = gs = bs = None
    if all_have_colors and rs_all:
        rs = np.concatenate(rs_all)[::step]
        gs = np.concatenate(gs_all)[::step]
        bs = np.concatenate(bs_all)[::step]
    return xs, ys, zs, rs, gs, bs, cloud_offset


def _parse_ply(file_path, max_pts=500_000):
    """PLY ASCII ou binaire → (xs, ys, zs, rs, gs, bs, cloud_offset) float32/float64 numpy.

    [Domaine 1] Offset déduit du minimum du nuage (float64 si propriété double,
    arrondi à 1 m pour float32 source).
    """
    import numpy as np
    from plyfile import PlyData
    ply  = PlyData.read(file_path)
    v    = ply["vertex"]
    # [D1] Lire en float64 pour préserver la précision avant soustraction offset
    xs_f64 = np.array(v["x"], dtype=np.float64)
    ys_f64 = np.array(v["y"], dtype=np.float64)
    zs_f64 = np.array(v["z"], dtype=np.float64)
    if len(xs_f64) == 0:
        raise RuntimeError("Le fichier PLY ne contient aucun vertex.")

    # [D1] Offset = minimum (arrondi à 1 m pour éviter un offset instable)
    cloud_offset = (
        float(np.floor(xs_f64.min())),
        float(np.floor(ys_f64.min())),
        float(np.floor(zs_f64.min())),
    )
    xs = (xs_f64 - cloud_offset[0]).astype(np.float32)
    ys = (ys_f64 - cloud_offset[1]).astype(np.float32)
    zs = (zs_f64 - cloud_offset[2]).astype(np.float32)

    step = max(1, len(xs) // max_pts)
    xs, ys, zs = xs[::step], ys[::step], zs[::step]

    rs = gs = bs = None
    try:
        prop_names = v.data.dtype.names or []
        if "red" in prop_names:
            rs = np.array(v["red"],   dtype=np.float32)[::step] / 255.0
            gs = np.array(v["green"], dtype=np.float32)[::step] / 255.0
            bs = np.array(v["blue"],  dtype=np.float32)[::step] / 255.0
    except Exception:
        pass
    return xs, ys, zs, rs, gs, bs, cloud_offset


def _to_binary_response(xs, ys, zs, fmt, rs=None, gs=None, bs=None,
                        cloud_offset=(0.0, 0.0, 0.0)):
    """Encode → réponse HTTP binaire Float32.

    [Domaine 1] Header 40 B (v2 — remplace l'ancien 16 B) :
      [0-3]   uint32   count         — nombre de points après décimation
      [4-7]   float32  zMin          — altitude min en coordonnées locales (m)
      [8-11]  float32  zMax          — altitude max en coordonnées locales (m)
      [12-15] uint32   flags         — bit 0 = has_rgb
      [16-23] float64  cloudOffsetX  — offset X soustrait → reconstitution géo
      [24-31] float64  cloudOffsetY  — offset Y soustrait
      [32-39] float64  cloudOffsetZ  — offset Z soustrait

    Body (little-endian float32) — coordonnées LOCALES (geo - offset) :
      Sans RGB : N × 12 B  →  x, y, z
      Avec RGB : N × 24 B  →  x, y, z, r, g, b  (rgb ∈ [0, 1])

    Le client reconstitue les coords géo : geo_x = local_x + cloudOffsetX
    """
    import struct, numpy as np
    from flask import Response
    count   = len(xs)
    has_rgb = rs is not None
    flags   = 1 if has_rgb else 0

    # Header 40 B : "<IffI ddd" = uint32(4)+float32(4)+float32(4)+uint32(4)+float64(8)×3
    header = struct.pack(
        "<IffI ddd",
        count,
        float(zs.min()), float(zs.max()),
        flags,
        float(cloud_offset[0]), float(cloud_offset[1]), float(cloud_offset[2])
    )
    if has_rgb:
        body = np.column_stack([xs, ys, zs, rs, gs, bs]).astype(np.float32)
    else:
        body = np.column_stack([xs, ys, zs]).astype(np.float32)
    return Response(
        header + body.tobytes(),
        mimetype="application/octet-stream",
        headers={
            "X-Point-Count"  : str(count),
            "X-Format"       : fmt,
            "X-Has-Colors"   : "true" if has_rgb else "false",
            "X-Scale-Unit"   : "m",
            "X-Cloud-Offset" : f"{cloud_offset[0]},{cloud_offset[1]},{cloud_offset[2]}",
            "Access-Control-Expose-Headers":
                "X-Point-Count, X-Format, X-Has-Colors, X-Scale-Unit, X-Cloud-Offset",
        },
    )


def _dispatch_parse(ext, tmp_path, max_pts=500_000):
    """Routeur : extension → parseur. Retourne (xs, ys, zs, rs, gs, bs, cloud_offset)."""
    if ext in ("las", "laz"):
        return _parse_las(tmp_path, max_pts)
    if ext == "e57":
        return _parse_e57(tmp_path, max_pts)
    if ext == "ply":
        return _parse_ply(tmp_path, max_pts)
    raise ValueError(ext)


# ── GET /pointcloud/tools ─────────────────────────────────────────────────────

@app.route("/pointcloud/tools", methods=["GET"])
def pointcloud_tools():
    """Disponibilité des librairies de parsing sur ce serveur."""
    libs, fmts = {}, []
    for pkg, exts in [("laspy", ["las", "laz"]), ("pye57", ["e57"]), ("plyfile", ["ply"])]:
        ok = True
        try: __import__(pkg)
        except ImportError: ok = False
        libs[pkg] = ok
        if ok: fmts += exts
    return jsonify({"libraries": libs, "supported_formats": fmts, "scale_unit": "m"})


# ── POST /pointcloud/parse  — JSON (compatibilité) ───────────────────────────
#
# Form-data : file=<fichier .las/.laz/.e57/.ply>
# Réponse   : { "points": [{x,y,z}…], "count": N, "format": str, "bounds": {…} }
# ─────────────────────────────────────────────────────────────────────────────
@app.route("/pointcloud/parse", methods=["POST"])
def pointcloud_parse():
    import numpy as np
    f = request.files.get("file")
    if not f:
        return jsonify({"error": "Champ 'file' manquant"}), 400

    ext = f.filename.rsplit(".", 1)[-1].lower() if "." in f.filename else ""
    if ext not in ("las", "laz", "e57", "ply"):
        return jsonify({"error": f"Format '.{ext}' non supporté. Formats acceptés : las, laz, e57, ply"}), 415

    with _tempfile.NamedTemporaryFile(suffix=f".{ext}", delete=False) as tmp:
        f.save(tmp.name); tmp_path = tmp.name

    try:
        xs, ys, zs, rs, gs, bs, cloud_offset = _dispatch_parse(ext, tmp_path)
        if not len(xs):
            return jsonify({"error": "Aucun point extrait. Fichier vide ou corrompu."}), 422
        # [D1] Les coords sont déjà locales (geo - cloud_offset) — reconstruire geo pour JSON
        off_x, off_y, off_z = cloud_offset
        pts = [{"x": float(xs[i]) + off_x, "y": float(ys[i]) + off_y, "z": float(zs[i]) + off_z}
               for i in range(len(xs))]
        if rs is not None:
            for i in range(len(pts)):
                pts[i].update({"r": float(rs[i]), "g": float(gs[i]), "b": float(bs[i])})
        return jsonify({
            "points": pts, "count": len(pts), "format": ext,
            "has_colors": rs is not None, "scale_unit": "m",
            "bounds": {
                "xMin": float(xs.min()), "xMax": float(xs.max()),
                "yMin": float(ys.min()), "yMax": float(ys.max()),
                "zMin": float(zs.min()), "zMax": float(zs.max()),
            },
        })
    except ImportError as e:
        pkg = str(e).split("'")[1] if "'" in str(e) else str(e)
        return jsonify({"error": f"Bibliothèque manquante côté serveur : pip install {pkg}"}), 501
    except (RuntimeError, ValueError) as e:
        return jsonify({"error": str(e)}), 422
    except Exception as e:
        return jsonify({"error": f"Erreur parsing : {e}"}), 500
    finally:
        try: os.unlink(tmp_path)
        except OSError: pass


# ── POST /pointcloud/parse-binary  — LAS/LAZ/E57/PLY → Float32 binaire ───────
#
# Form-data : file=<fichier>
# Réponse   : header 12 B (uint32 count | float32 zMin | float32 zMax)
#           + count × 12 B (float32 x, y, z interleaved, little-endian)
#
# Headers HTTP exposés :
#   X-Point-Count   nombre de points après décimation (≤ 500 000)
#   X-Format        extension source (las|laz|e57|ply)
#   X-Scale-Unit    toujours "m" (mètres)
#
# Avantages vs JSON :
#   • ~3× moins de données réseau
#   • ArrayBuffer côté JS → Float32Array zero-copy vers le Web Worker
#   • Pas de parse JSON sur le thread principal → UI non bloquée
# ──────────────────────────────────────────────────────────────────────────────
@app.route("/pointcloud/parse-binary", methods=["POST"])
def pointcloud_parse_binary():
    f = request.files.get("file")
    if not f:
        return jsonify({"error": "Champ 'file' manquant"}), 400

    ext = f.filename.rsplit(".", 1)[-1].lower() if "." in f.filename else ""
    if ext not in ("las", "laz", "e57", "ply"):
        return jsonify({"error": f"Format '.{ext}' non supporté. Formats acceptés : las, laz, e57, ply"}), 415

    with _tempfile.NamedTemporaryFile(suffix=f".{ext}", delete=False) as tmp:
        f.save(tmp.name); tmp_path = tmp.name

    try:
        xs, ys, zs, rs, gs, bs, cloud_offset = _dispatch_parse(ext, tmp_path, max_pts=500_000)
        if not len(xs):
            return jsonify({"error": "Aucun point extrait. Fichier vide ou corrompu."}), 422
        # [D1] Passer cloud_offset → inclus dans le header 40B de la réponse
        return _to_binary_response(xs, ys, zs, ext, rs, gs, bs, cloud_offset)
    except ImportError as e:
        pkg = str(e).split("'")[1] if "'" in str(e) else str(e)
        return jsonify({"error": f"Bibliothèque manquante côté serveur : pip install {pkg}"}), 501
    except (RuntimeError, ValueError) as e:
        return jsonify({"error": str(e)}), 422
    except Exception as e:
        return jsonify({"error": f"Erreur parsing : {e}"}), 500
    finally:
        try: os.unlink(tmp_path)
        except OSError: pass


# ──────────────────────────────────────────────────────────────
# POST /pointcloud/query   — KDTree nearest-neighbor côté serveur
#
# Corps JSON : { "x": ..., "y": ..., "z": ..., "k": 5 }
# Réponse   : { "points": [{x,y,z,dist}, …] }
# Nécessite que le nuage ait été chargé via /pointcloud/parse
# ──────────────────────────────────────────────────────────────

_pc_kdtree  = None     # scipy.spatial.KDTree
_pc_points  = None     # np.ndarray (N,3)

@app.route("/pointcloud/load-kdtree", methods=["POST"])
def pointcloud_load_kdtree():
    global _pc_kdtree, _pc_points
    try:
        from scipy.spatial import KDTree
        import numpy as np
    except ImportError:
        return jsonify({"error": "scipy/numpy non disponible"}), 501

    data = request.get_json(silent=True) or {}
    pts  = data.get("points")
    if not pts:
        return jsonify({"error": "Champ 'points' manquant"}), 400

    _pc_points = np.array([[p["x"], p["y"], p["z"]] for p in pts], dtype=np.float64)
    _pc_kdtree = KDTree(_pc_points)
    return jsonify({"status": "ok", "count": len(_pc_points)})


@app.route("/pointcloud/query", methods=["POST"])
def pointcloud_query():
    global _pc_kdtree, _pc_points
    if _pc_kdtree is None:
        return jsonify({"error": "KDTree non initialisé — appelez /pointcloud/load-kdtree d'abord"}), 412

    import numpy as np
    data   = request.get_json(silent=True) or {}
    x, y, z = data.get("x", 0), data.get("y", 0), data.get("z", 0)
    k      = min(int(data.get("k", 5)), 50)

    dists, idxs = _pc_kdtree.query([[x, y, z]], k=k)
    results = [
        {"x": float(_pc_points[i, 0]), "y": float(_pc_points[i, 1]),
         "z": float(_pc_points[i, 2]), "dist": float(dists[0][j])}
        for j, i in enumerate(idxs[0])
    ]
    return jsonify({"points": results})


if __name__ == "__main__":
    print("=" * 60)
    print("  Plateforme MMS — Visualisation + Floutage IA")
    print("=" * 60)
    print(f"  Dossier      : {STATIC_DIR}")
    print(f"  Modèle YOLO  : {MODEL_PATH}")
    print(f"  Port         : {PORT}")
    print()
    print(f"  PLATEFORME   → http://localhost:{PORT}/")
    print()
    print(f"  API floutage :")
    print(f"    GET  http://localhost:{PORT}/health")
    print(f"    POST http://localhost:{PORT}/blur          (synchrone)")
    print(f"    POST http://localhost:{PORT}/blur-async    (asynchrone)")
    print()
    print(f"  API navigation :")
    print(f"    POST http://localhost:{PORT}/generate-nav  (format MMS classique)")
    print(f"    POST http://localhost:{PORT}/generate-dvv  (format DVV multi-CSV+DXF)")
    print("=" * 60)
    print("  Ouvrez http://localhost:{PORT}/ dans votre navigateur".format(PORT=PORT))
    print("  Ctrl+C pour arrêter le serveur")
    print()

    app.run(
        host="0.0.0.0",
        port=PORT,
        debug=False,
        threaded=True,   # Accepte plusieurs connexions simultanées
    )
