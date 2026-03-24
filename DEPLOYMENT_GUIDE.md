# 🚀 Guide de Déploiement - Plateforme MMS Visualisateur

## Option 1 : Hébergement sur Render.com (RECOMMANDÉ - GRATUIT)

### Étapes de déploiement :

#### 1. **Créer un compte Render**
   - Allez sur https://render.com
   - Inscrivez-vous avec votre compte GitHub
   - Autorisez Render à accéder à vos repositories

#### 2. **Préparition du dépôt Git**
```bash
cd c:\Users\Elfadili\Desktop\AMAL_clambim\01-PLATEFORME_AMAL\plateforme-mms-visualisateur
git init
git add .
git commit -m "Initial commit - MMS Visualisateur Platform"
git remote add origin https://github.com/YOUR_USERNAME/plateforme-mms-visualisateur.git
git push -u origin main
```

#### 3. **Déployer sur Render**
   - Allez sur https://dashboard.render.com
   - Cliquez sur "New +" → "Web Service"
   - Sélectionnez votre repository
   - Configuration automatique :
     - **Build Command** : `pip install -r requirements.txt`
     - **Start Command** : `gunicorn --bind 0.0.0.0:$PORT --timeout 120 server:app`
     - **Runtime** : Python 3.11
   - Cliquez sur "Deploy"

#### 4. **Votre plateforme sera accessible à** :
   ```
   https://plateforme-mms-visualisateur.onrender.com
   ```

---

## Option 2 : Hébergement sur Heroku (Alternative)

**Note** : Heroku a changé sa politique tarifaire (gratuit supprimé en nov 2022)
Voir : https://www.heroku.com/pricing

---

## Option 3 : Hébergement sur Railway (Gratuit - $5/mois crédit)

### Étapes :
1. Allez sur https://railway.app
2. Connectez votre GitHub
3. Créez un nouveau projet
4. Sélectionnez votre repository
5. Railway détectera automatiquement `Procfile` et déploiera

---

## Option 4 : Hébergement sur PythonAnywhere (Gratuit avec limitations)

1. Allez sur https://www.pythonanywhere.com
2. Créez un compte
3. Uploadez vos fichiers via Web Console
4. Configurez une application Flask
5. Votre URL : `https://votrenomutilisateur.pythonanywhere.com`

---

## Variables d'environnement requises

Ajoutez ces variables dans le dashboard du service d'hébergement :

```
FLASK_ENV=production
PORT=8080
```

---

## Test Local Avant Déploiement

```bash
# 1. Installer les dépendances
pip install -r requirements.txt

# 2. Lancer le serveur localement
python server.py

# 3. Accéder à http://localhost:5000
```

---

## Dépannage

### Le modèle YOLO est trop volumineux (2.6GB)

**Problème** : `yolo11n-seg.pt` (~2.6 GB) dépasse la limite de Render (~2GB)

**Solutions** :

1. **Ne pas inclure le modèle dans le git** :
   ```bash
   echo "yolo11n-seg.pt" >> .gitignore
   ```

2. **Télécharger le modèle au démarrage** (dans `server.py`) :
   ```python
   from ultralytics import YOLO
   model = YOLO('yolov11n-seg.pt')  # Auto-télécharge si absent
   ```

3. **Utiliser un stockage cloud** (AWS S3, Firebase Storage) :
   - Uploadez le modèle sur un bucket S3
   - Téléchargez-le au démarrage du serveur

---

## Domaine personnalisé (optionnel)

Render fournit un domaine gratuit `.onrender.com`. Pour un domaine personnalisé :
1. Achetez un domaine (Namecheap, GoDaddy, Google Domains)
2. Dans Render → Settings → Custom Domain
3. Pointez les DNS vers Render

---

## Monitoring et Logs

### Sur Render :
- Dashboard → Votre service → Logs
- Voir les erreurs de déploiement en temps réel

### Commande pour voir les logs :
```bash
render logs --service plateforme-mms-visualisateur
```

---

## Mise à Jour de la Plateforme

Pour déployer une nouvelle version :

```bash
git add .
git commit -m "Update: description of changes"
git push origin main
```

Render redéploiera automatiquement après 30 secondes.

---

## Support Fichiers Statiques

Les fichiers suivants seront servis automatiquement :
- `index.html` (page principale)
- `app.js`, `upload.js`, `style.css`
- Dossiers : `css/`, `js/`, `images/`, `Potree_1.8.2/`

---

## Limitations Render (Plan Gratuit)

- **RAM** : 0.5 GB
- **Disque** : 1 GB
- **CPU** : Partagé (peut être lent)
- **Inactivité** : Service suspendu après 15 min d'inactivité
- **Restart** : Quotidien à 3h du matin UTC

**Pour contourner** : Upgrade à $7/mois pour instance dédiée

---

## Contacts & Support

- **Render Support** : https://support.render.com
- **Documentation** : https://docs.render.com
- **Status Page** : https://render-status.com

---

**Dernière mise à jour** : 24 mars 2026
