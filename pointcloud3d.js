'use strict';
// ============================================================
// pointcloud3d.js  —  Renderer ReCap-style (Three.js)
// Dépendance  : three@0.150 (CDN global THREE)
// Computation : déléguée à pointcloud.worker.js (Web Worker)
//               → jamais de freeze UI, même sur 10M de points
// ============================================================

// ─── Mini OrbitControls (indépendant du CDN) ──────────────────────────────────

class MiniOrbit {
    constructor(camera, domElement) {
        this.camera  = camera;
        this.el      = domElement;
        this.target  = new THREE.Vector3();
        this.enableDamping   = true;
        this.dampingFactor   = 0.08;
        this.minDistance     = 0.05;
        this.maxDistance     = 10000;

        this._s    = { r: 10, theta: 0, phi: Math.PI / 3 };
        this._dt   = 0; this._dp = 0; this._dz = 0;
        this._pan  = new THREE.Vector3();
        this._m    = { down: false, btn: 0, lx: 0, ly: 0 };

        this._onDown  = this._onDown.bind(this);
        this._onMove  = this._onMove.bind(this);
        this._onUp    = this._onUp.bind(this);
        this._onWheel = this._onWheel.bind(this);
        domElement.addEventListener('mousedown',   this._onDown);
        domElement.addEventListener('mousemove',   this._onMove);
        window    .addEventListener('mouseup',     this._onUp);
        domElement.addEventListener('wheel',       this._onWheel, { passive: false });
        this._sync();
    }

    _sync() {
        const off  = this.camera.position.clone().sub(this.target);
        this._s.r  = Math.max(off.length(), 0.01);
        this._s.phi   = Math.acos(Math.max(-1, Math.min(1, off.y / this._s.r)));
        this._s.theta = Math.atan2(off.x, off.z);
    }

    _syncFromCamera() { this._sync(); }  // alias public

    _onDown(e) { this._m.down = true; this._m.btn = e.button; this._m.lx = e.clientX; this._m.ly = e.clientY; }
    _onUp()    { this._m.down = false; }
    _onMove(e) {
        if (!this._m.down) return;
        const dx = e.clientX - this._m.lx, dy = e.clientY - this._m.ly;
        this._m.lx = e.clientX; this._m.ly = e.clientY;
        if (this._m.btn === 0) {
            this._dt -= dx * 0.005; this._dp -= dy * 0.005;
        } else if (this._m.btn === 2) {
            const sc = this._s.r * 0.001;
            const r  = new THREE.Vector3().crossVectors(
                this.camera.getWorldDirection(new THREE.Vector3()), this.camera.up).normalize();
            this._pan.addScaledVector(r, -dx * sc);
            this._pan.addScaledVector(this.camera.up, dy * sc);
        }
    }
    _onWheel(e) { e.preventDefault(); this._dz += e.deltaY > 0 ? 0.1 : -0.1; }

    update() {
        const s = this._s;
        s.theta += this._dt * 0.5; this._dt *= (1 - this.dampingFactor);
        s.phi   += this._dp * 0.5; this._dp *= (1 - this.dampingFactor);
        s.r     *= (1 + this._dz * 0.5); this._dz *= (1 - this.dampingFactor);
        s.phi = Math.max(0.05, Math.min(Math.PI - 0.05, s.phi));
        s.r   = Math.max(this.minDistance, Math.min(this.maxDistance, s.r));
        this.target.add(this._pan); this._pan.set(0, 0, 0);
        this.camera.position.set(
            this.target.x + s.r * Math.sin(s.phi) * Math.sin(s.theta),
            this.target.y + s.r * Math.cos(s.phi),
            this.target.z + s.r * Math.sin(s.phi) * Math.cos(s.theta)
        );
        this.camera.lookAt(this.target);
    }

    dispose() {
        this.el.removeEventListener('mousedown',  this._onDown);
        this.el.removeEventListener('mousemove',  this._onMove);
        window .removeEventListener('mouseup',    this._onUp);
        this.el.removeEventListener('wheel',      this._onWheel);
    }
}

// ─── Module principal ─────────────────────────────────────────────────────────

const PC3D = (() => {

    // Three.js objects
    let canvas, scene, camera, renderer, controls, animId;
    let pointsMesh = null, highlightMesh = null;
    const measureObjects = [];

    // Worker
    let worker = null;
    let _queryId  = 0;
    const _queryCallbacks = new Map();   // id → { resolve, reject }

    // State
    let pivot     = { x: 0, y: 0, z: 0 };
    let measureMode  = null;
    let pickPoints   = [];
    let hoveredPoint = null;    // {x,y,z} (local coords = geo - CLOUD_OFFSET)
    let _ready    = false;
    let _mouseThrottle = 0;
    let _cameraMarker = null;   // Mesh sphère orange = position du panorama actif

    // ── Public API ─────────────────────────────────────────────────────────────

    function init(cvs, data, hasColors = false) {
        if (!cvs || !data || data.length === 0) { console.warn('PC3D.init: canvas ou data manquant'); return; }
        if (typeof THREE === 'undefined')        { console.warn('PC3D: Three.js non chargé');           return; }

        // Masquer immédiatement le message "Aucun nuage chargé" — ne pas attendre LOD0
        { const empty = document.getElementById('pc3d-empty'); if (empty) empty.style.display = 'none'; }

        canvas = cvs;
        _ready = false;
        _showProgress(0);

        _buildScene();

        let xyzBuf, count, stride;

        if (data instanceof Float32Array) {
            // ── Chemin rapide : Float32Array interleaved reçu du serveur binaire ──
            // stride 6 = xyzrgb, stride 3 = xyz seul
            stride = hasColors ? 6 : 3;
            count  = data.length / stride;
            xyzBuf = data;
            console.log(`Rendu 3D déclenché avec ${count.toLocaleString()} points`
                + ` (Float32Array, hasColors=${hasColors}, stride=${stride})`);
        } else {
            // ── Chemin classique : [{x,y,z}] → Float32Array ──────────────────────
            stride = 3;
            count  = data.length;
            xyzBuf = new Float32Array(count * 3);
            for (let i = 0; i < count; i++) {
                xyzBuf[i * 3] = data[i].x; xyzBuf[i * 3 + 1] = data[i].y; xyzBuf[i * 3 + 2] = data[i].z;
            }
            console.log(`Rendu 3D déclenché avec ${count.toLocaleString()} points (object→Float32Array)`);
        }

        _startWorker();
        worker.postMessage(
            { type: 'init', xyzBuffer: xyzBuf, count, stride, hasColors, maxDisplay: 80000 },
            [xyzBuf.buffer]
        );
    }

    // [Domaine 2+4] updateCamera reçoit des coordonnées géo (Lambert93).
    // Conversion : géo → local (géo − CLOUD_OFFSET) → scène (local − pivot)
    function updateCamera(geoX, geoY, geoZ) {
        if (!controls) return;
        const off = window.CLOUD_OFFSET || { x: 0, y: 0, z: 0 };
        const lx = (geoX - off.x) - pivot.x;
        const ly = (geoY - off.y) - pivot.y;
        const lz = (geoZ - off.z) - pivot.z;
        controls.target.set(lx, ly, lz);
        camera.position.set(lx, ly + 2, lz + 5);
        controls._syncFromCamera();
    }

    // [Domaine 4] Marqueur sphère orange = position du panorama actif dans le nuage
    function placeCameraMarker(geoX, geoY, geoZ) {
        if (!scene) return;
        removeCameraMarker();
        const off = window.CLOUD_OFFSET || { x: 0, y: 0, z: 0 };
        const lx = (geoX - off.x) - pivot.x;
        const ly = (geoY - off.y) - pivot.y;
        const lz = (geoZ - off.z) - pivot.z;
        _cameraMarker = new THREE.Mesh(
            new THREE.SphereGeometry(0.3, 12, 12),
            new THREE.MeshBasicMaterial({ color: 0xff6600 })
        );
        _cameraMarker.position.set(lx, ly, lz);
        scene.add(_cameraMarker);
    }

    function removeCameraMarker() {
        if (_cameraMarker) { scene?.remove(_cameraMarker); _cameraMarker = null; }
    }

    function setMeasureMode(mode) {
        measureMode = mode; pickPoints = [];
        _hudClear();
        if (canvas) canvas.style.cursor = mode ? 'crosshair' : 'grab';
        _setBtnActive('pc3d-btn-coords', mode === 'coordinates');
        _setBtnActive('pc3d-btn-dist',   mode === 'distance');
    }

    function resetMeasure() {
        pickPoints = [];
        for (const o of measureObjects) scene?.remove(o);
        measureObjects.length = 0;
        _hudClear();
    }

    function destroy() {
        if (animId)   cancelAnimationFrame(animId);
        if (renderer) renderer.dispose();
        if (controls) controls.dispose();
        if (worker)   { worker.terminate(); worker = null; }
        window.removeEventListener('resize', _onResize);
        if (canvas) {
            canvas.removeEventListener('mousemove', _onMouseMove);
            canvas.removeEventListener('click',     _onMouseClick);
        }
        _ready = false;
        // Ré-afficher le message vide lors d'une destruction propre
        const empty = document.getElementById('pc3d-empty'); if (empty) empty.style.display = 'flex';
    }

    // ── Worker management ──────────────────────────────────────────────────────

    function _startWorker() {
        if (worker) { worker.terminate(); }
        worker = new Worker('pointcloud.worker.js');
        worker.onmessage = _handleWorkerMessage;
        worker.onerror   = (e) => console.error('PC3D Worker error:', e.message);
    }

    function _handleWorkerMessage(e) {
        const msg = e.data;
        switch (msg.type) {

            case 'lod0':
                // Premier rendu immédiat (10K pts) — apparaît en <100ms
                pivot = msg.pivot;
                console.log('🔍 [PC3D] Données reçues pour le rendu LOD0:', {
                    count:    msg.count,
                    pivot:    msg.pivot,
                    positions: msg.positions ? `Float32Array(${msg.positions.length})` : null,
                    colors:    msg.colors    ? `Float32Array(${msg.colors.length})`    : null,
                });
                _updateGeometry(msg.positions, msg.colors, msg.count);
                _showProgress(15);
                _ready = true;   // UI débloquée dès le premier LOD
                _fitCamera(msg.pivot);
                // Masquer le message "Aucun nuage chargé"
                { const empty = document.getElementById('pc3d-empty'); if (empty) empty.style.display = 'none'; }
                console.log(`✅ LOD0: ${msg.count.toLocaleString()} pts affichés`);
                break;

            case 'lod1':
                // Remplacement par le LOD complet (50-80K pts)
                _updateGeometry(msg.positions, msg.colors, msg.count);
                _showProgress(60);
                console.log(`✅ LOD1: ${msg.count.toLocaleString()} pts affichés`);
                break;

            case 'progress':
                _showProgress(msg.percent);
                break;

            case 'ready':
                _showProgress(100);
                setTimeout(() => _hideProgress(), 800);
                console.log(`🎯 PC3D prêt — ${msg.totalCount.toLocaleString()} pts (Octree complet en worker)`);
                break;

            case 'queryResult':
                // Résoudre la promesse de picking en attente
                const cb = _queryCallbacks.get(msg.id);
                if (cb) { _queryCallbacks.delete(msg.id); cb.resolve({ idx: msg.idx, point: msg.point }); }
                break;
        }
    }

    // ── Three.js scene ─────────────────────────────────────────────────────────

    function _buildScene() {
        if (renderer) { renderer.dispose(); renderer = null; }
        if (animId)   { cancelAnimationFrame(animId); animId = null; }
        if (controls) { controls.dispose(); controls = null; }

        scene = new THREE.Scene();
        scene.background = new THREE.Color(0x111820);

        const W = canvas.clientWidth  || canvas.parentElement?.clientWidth  || 800;
        const H = canvas.clientHeight || canvas.parentElement?.clientHeight || 600;

        camera   = new THREE.PerspectiveCamera(60, W / H, 0.01, 10000);
        camera.position.set(0, 0, 20);

        renderer = new THREE.WebGLRenderer({ canvas, antialias: false, powerPreference: 'high-performance' });
        renderer.setPixelRatio(Math.min(window.devicePixelRatio, 2));
        renderer.setSize(W, H);

        controls = new MiniOrbit(camera, canvas);
        controls.minDistance = 0.05;
        controls.maxDistance = 5000;

        // Highlight sphere
        highlightMesh = new THREE.Mesh(
            new THREE.SphereGeometry(0.06, 10, 10),
            new THREE.MeshBasicMaterial({ color: 0xffff00 })
        );
        highlightMesh.visible = false;
        scene.add(highlightMesh);

        scene.add(new THREE.GridHelper(20, 20, 0x334455, 0x223344));

        canvas.addEventListener('mousemove', _onMouseMove);
        canvas.addEventListener('click',     _onMouseClick);
        canvas.addEventListener('contextmenu', e => { e.preventDefault(); resetMeasure(); });
        window.addEventListener('resize', _onResize);

        _animate();
    }

    function _updateGeometry(positions, colors, count) {
        const geo = new THREE.BufferGeometry();
        geo.setAttribute('position', new THREE.BufferAttribute(positions, 3));
        geo.setAttribute('color',    new THREE.BufferAttribute(colors,    3));
        geo.computeBoundingSphere();

        const mat = new THREE.PointsMaterial({ size: 0.04, vertexColors: true, sizeAttenuation: true });
        const newMesh = new THREE.Points(geo, mat);

        if (pointsMesh) { scene.remove(pointsMesh); pointsMesh.geometry.dispose(); }
        pointsMesh = newMesh;
        scene.add(pointsMesh);
    }

    function _fitCamera(piv) {
        if (!pointsMesh?.geometry?.boundingSphere) return;
        const s = pointsMesh.geometry.boundingSphere;
        controls.target.set(s.center.x, s.center.y, s.center.z);
        camera.position.set(s.center.x, s.center.y - s.radius * 1.5, s.center.z + s.radius * 0.5);
        controls._syncFromCamera();
    }

    // ── Mouse picking (async via worker) ───────────────────────────────────────

    function _onMouseMove(e) {
        if (!_ready || !worker) return;
        const now = performance.now();
        if (now - _mouseThrottle < 50) return;
        _mouseThrottle = now;

        const ray = _getRay(e);
        const id  = ++_queryId;

        const p = new Promise((resolve) => _queryCallbacks.set(id, { resolve }));
        worker.postMessage({ type: 'query', id, ...ray, maxPerp2: (0.4) ** 2 });

        p.then(({ idx, point }) => {
            if (point) {
                hoveredPoint = point;
                highlightMesh.position.set(point.x - pivot.x, point.y - pivot.y, point.z - pivot.z);
                highlightMesh.visible = true;
                if (!measureMode) _hudShowCoords(point, null);
            } else {
                hoveredPoint = null;
                highlightMesh.visible = false;
                if (!measureMode) _hudClear();
            }
        });
    }

    function _onMouseClick(e) {
        if (!measureMode || !hoveredPoint) return;
        const p = hoveredPoint;

        if (measureMode === 'coordinates') {
            _addPickSphere(p, 0x00ff88);
            _hudShowCoords(p, null);
            _dispatchPick({ mode: 'coordinates', p1: p });
        } else if (measureMode === 'distance') {
            pickPoints.push(p);
            _addPickSphere(p, pickPoints.length === 1 ? 0x00ff88 : 0xff8800);
            if (pickPoints.length === 2) {
                const dist = _dist3D(pickPoints[0], pickPoints[1]);
                _addLine(pickPoints[0], pickPoints[1]);
                _hudShowCoords(pickPoints[0], { p2: pickPoints[1], dist });
                _dispatchPick({ mode: 'distance', p1: pickPoints[0], p2: pickPoints[1], dist });
                pickPoints = [];
            } else {
                _hudShowCoords(p, { awaiting: true });
            }
        }
    }

    function _getRay(e) {
        const rect = canvas.getBoundingClientRect();
        const ndc  = new THREE.Vector2(
            ((e.clientX - rect.left) / rect.width)  * 2 - 1,
           -((e.clientY - rect.top)  / rect.height) * 2 + 1
        );
        const rc = new THREE.Raycaster();
        rc.setFromCamera(ndc, camera);
        const { origin: o, direction: d } = rc.ray;
        // Convertir en coords locales (worker stocke en local = world - pivot)
        return {
            ox: o.x, oy: o.y, oz: o.z,
            dx: d.x, dy: d.y, dz: d.z
        };
    }

    // ── Helpers ────────────────────────────────────────────────────────────────

    function _dist3D(a, b) {
        return Math.sqrt((b.x-a.x)**2 + (b.y-a.y)**2 + (b.z-a.z)**2);
    }

    function _addPickSphere(p, color) {
        const m = new THREE.Mesh(
            new THREE.SphereGeometry(0.09, 10, 10),
            new THREE.MeshBasicMaterial({ color })
        );
        m.position.set(p.x - pivot.x, p.y - pivot.y, p.z - pivot.z);
        m.userData.isMeasure = true;
        scene.add(m);
        measureObjects.push(m);
    }

    function _addLine(a, b) {
        const geo = new THREE.BufferGeometry().setFromPoints([
            new THREE.Vector3(a.x-pivot.x, a.y-pivot.y, a.z-pivot.z),
            new THREE.Vector3(b.x-pivot.x, b.y-pivot.y, b.z-pivot.z)
        ]);
        const l = new THREE.Line(geo, new THREE.LineBasicMaterial({ color: 0x00bfff, linewidth: 2 }));
        l.userData.isMeasure = true;
        scene.add(l); measureObjects.push(l);
    }

    // [Domaine 2+3] Enrichit l'événement avec les coordonnées géo (+ CLOUD_OFFSET)
    function _dispatchPick(detail) {
        const off = window.CLOUD_OFFSET || { x: 0, y: 0, z: 0 };
        if (detail.p1) {
            detail.p1geo = { x: detail.p1.x + off.x, y: detail.p1.y + off.y, z: detail.p1.z + off.z };
        }
        if (detail.p2) {
            detail.p2geo = { x: detail.p2.x + off.x, y: detail.p2.y + off.y, z: detail.p2.z + off.z };
        }
        document.dispatchEvent(new CustomEvent('pc3d:pick', { detail }));
    }

    // ── HUD ────────────────────────────────────────────────────────────────────

    // [Domaine 2] p est en coordonnées locales (géo − CLOUD_OFFSET).
    // On affiche les coordonnées géo réelles en ajoutant CLOUD_OFFSET.
    function _hudShowCoords(p, extra) {
        const hud = document.getElementById('pc3d-hud');
        if (!hud) return;
        const off = window.CLOUD_OFFSET || { x: 0, y: 0, z: 0 };
        const gX = p.x + off.x, gY = p.y + off.y, gZ = p.z + off.z;
        let html = `<table class="pc3d-table">
            <tr><td class="pc3d-lbl">X</td><td class="pc3d-val">${gX.toFixed(3)}</td></tr>
            <tr><td class="pc3d-lbl">Y</td><td class="pc3d-val">${gY.toFixed(3)}</td></tr>
            <tr><td class="pc3d-lbl">Z</td><td class="pc3d-val">${gZ.toFixed(3)}</td></tr>
        </table>`;
        if (extra?.awaiting) {
            html += `<div class="pc3d-hint">📍 Cliquez sur le 2ᵉ point</div>`;
        } else if (extra?.dist !== undefined) {
            const dH = Math.sqrt((extra.p2.x-p.x)**2+(extra.p2.y-p.y)**2).toFixed(3);
            const dZ = Math.abs(extra.p2.z - p.z).toFixed(3);
            html += `<div class="pc3d-dist-block">
                <div class="pc3d-dist-row"><span>📏 3D</span><strong>${extra.dist.toFixed(3)} m</strong></div>
                <div class="pc3d-dist-row"><span>↔ Horiz</span><strong>${dH} m</strong></div>
                <div class="pc3d-dist-row"><span>↕ ΔZ</span><strong>${dZ} m</strong></div>
            </div>`;
        }
        hud.innerHTML = html;
        hud.style.display = 'block';
    }

    function _hudClear() {
        const hud = document.getElementById('pc3d-hud');
        if (hud) { hud.innerHTML = ''; hud.style.display = 'none'; }
    }

    // ── Progress bar ───────────────────────────────────────────────────────────

    function _showProgress(pct) {
        const bar  = document.getElementById('pc3d-progress-bar');
        const wrap = document.getElementById('pc3d-progress');
        if (!bar || !wrap) return;
        wrap.style.display = 'flex';
        bar.style.width    = `${pct}%`;
        const label = wrap.querySelector('.pc3d-progress-label');
        if (label) label.textContent = pct < 100
            ? (pct < 20 ? '⚡ Affichage rapide…' : pct < 60 ? '🔨 Chargement LOD…' : '🌳 Construction Octree…')
            : '✅ Prêt';
    }

    function _hideProgress() {
        const wrap = document.getElementById('pc3d-progress');
        if (wrap) wrap.style.display = 'none';
    }

    // ── Helpers UI ─────────────────────────────────────────────────────────────

    function _setBtnActive(id, active) {
        document.getElementById(id)?.classList.toggle('active', active);
    }

    // ── Render loop ────────────────────────────────────────────────────────────

    function _animate() {
        animId = requestAnimationFrame(_animate);
        controls?.update();
        renderer?.render(scene, camera);
    }

    function _onResize() {
        if (!renderer || !canvas) return;
        const W = canvas.clientWidth || 800, H = canvas.clientHeight || 600;
        camera.aspect = W / H;
        camera.updateProjectionMatrix();
        renderer.setSize(W, H);
    }

    return {
        init, updateCamera, setMeasureMode, resetMeasure, destroy,
        placeCameraMarker, removeCameraMarker,
        get isReady() { return _ready; }
    };
})();

window.PC3D = PC3D;
