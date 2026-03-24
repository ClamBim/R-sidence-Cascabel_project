'use strict';
// ============================================================
// pointcloud.worker.js  —  Web Worker pour le nuage de points
//
// Responsabilités (hors thread principal = jamais de freeze UI) :
//   1. Décimation progressive en 2 LOD (10 K → 50 K points affichés)
//   2. Construction des Float32Array geometry (positions + couleurs)
//   3. Construction et stockage de l'Octree complet en mémoire
//   4. Réponse aux requêtes de picking ray → nearest point
//
// Protocole (messages reçus / envoyés) :
//   ← { type:'init', xyzBuffer:Float32Array, count:N, stride:3|6, hasColors:bool, maxDisplay:50000 }
//   → { type:'lod0',  positions, colors, count, pivot, zMin, zMax }  (10K)
//   → { type:'progress', percent }
//   → { type:'lod1',  positions, colors, count, pivot, zMin, zMax }  (50K)
//   → { type:'ready', totalCount }
//   ← { type:'query', id, ox,oy,oz, dx,dy,dz, maxPerp2 }
//   → { type:'queryResult', id, idx, point:{x,y,z} | null }
// ============================================================

// ─── Octree ───────────────────────────────────────────────────────────────────

class OctreeNode {
    constructor(cx, cy, cz, halfSize, depth) {
        this.cx = cx; this.cy = cy; this.cz = cz;
        this.halfSize = halfSize;
        this.depth    = depth;
        this.pts      = [];     // Int32Array indices into _xyzBuf
        this.children = null;
    }

    insert(idx, lx, ly, lz, maxDepth, maxPts) {
        if (this.children) { this._child(lx, ly, lz).insert(idx, lx, ly, lz, maxDepth, maxPts); return; }
        this.pts.push(idx);
        if (this.pts.length > maxPts && this.depth < maxDepth) this._subdivide(maxDepth, maxPts);
    }

    _child(lx, ly, lz) {
        return this.children[(lx >= this.cx ? 1 : 0) | ((ly >= this.cy ? 1 : 0) << 1) | ((lz >= this.cz ? 1 : 0) << 2)];
    }

    _subdivide(maxDepth, maxPts) {
        const h = this.halfSize / 2;
        this.children = [];
        for (let i = 0; i < 8; i++) {
            this.children.push(new OctreeNode(
                this.cx + ((i & 1) ? h : -h),
                this.cy + ((i & 2) ? h : -h),
                this.cz + ((i & 4) ? h : -h),
                h, this.depth + 1
            ));
        }
        const saved = this.pts; this.pts = [];
        for (const idx of saved) {
            const base = idx * _stride;
            const lx = _xyzBuf[base]     - _px;
            const ly = _xyzBuf[base + 1] - _py;
            const lz = _xyzBuf[base + 2] - _pz;
            this._child(lx, ly, lz).insert(idx, lx, ly, lz, maxDepth, maxPts);
        }
    }

    nearestToRay(ox, oy, oz, dx, dy, dz, maxPerp2, best) {
        if (!this._rayBox(ox, oy, oz, dx, dy, dz)) return;
        if (this.children) {
            for (const c of this.children) c.nearestToRay(ox, oy, oz, dx, dy, dz, maxPerp2, best);
            return;
        }
        for (const idx of this.pts) {
            const base = idx * _stride;
            const lx = _xyzBuf[base]     - _px;
            const ly = _xyzBuf[base + 1] - _py;
            const lz = _xyzBuf[base + 2] - _pz;
            const ex = lx - ox, ey = ly - oy, ez = lz - oz;
            const t  = ex * dx + ey * dy + ez * dz;
            if (t < 0) continue;
            const d2 = (lx - (ox + dx * t)) ** 2 + (ly - (oy + dy * t)) ** 2 + (lz - (oz + dz * t)) ** 2;
            if (d2 < maxPerp2 && d2 < best.dist2) { best.dist2 = d2; best.idx = idx; }
        }
    }

    _rayBox(ox, oy, oz, dx, dy, dz) {
        const h = this.halfSize;
        let tMin = 0, tMax = 1e9;
        for (const [o, d, c] of [[ox, dx, this.cx], [oy, dy, this.cy], [oz, dz, this.cz]]) {
            if (Math.abs(d) < 1e-9) { if (Math.abs(o - c) > h) return false; continue; }
            let t1 = (c - h - o) / d, t2 = (c + h - o) / d;
            if (t1 > t2) [t1, t2] = [t2, t1];
            tMin = Math.max(tMin, t1); tMax = Math.min(tMax, t2);
            if (tMin > tMax) return false;
        }
        return tMax >= 0;
    }
}

// ─── État global du worker ────────────────────────────────────────────────────
let _xyzBuf   = null;   // Float32Array interleaved [x,y,z(,r,g,b) …]
let _count    = 0;
let _stride   = 3;      // 3 = xyz seul | 6 = xyzrgb
let _hasColors = false;
let _px = 0, _py = 0, _pz = 0;   // Pivot
let _zMin = 0, _zMax = 1;
let _octree   = null;

// ─── Dispatcher ───────────────────────────────────────────────────────────────
self.onmessage = (e) => {
    const { type } = e.data;
    if (type === 'init')  handleInit(e.data);
    if (type === 'query') handleQuery(e.data);
};

// ─── Init ─────────────────────────────────────────────────────────────────────
function handleInit({ xyzBuffer, count, stride = 3, hasColors = false, maxDisplay = 50000 }) {
    _xyzBuf    = xyzBuffer;   // Float32Array reçu par transfert (zero-copy)
    _count     = count;
    _stride    = stride;
    _hasColors = hasColors;

    // 1. Pivot + Z range
    let sx = 0, sy = 0, sz = 0;
    _zMin = Infinity; _zMax = -Infinity;
    for (let i = 0; i < count; i++) {
        const base = i * stride;
        const x = _xyzBuf[base], y = _xyzBuf[base + 1], z = _xyzBuf[base + 2];
        sx += x; sy += y; sz += z;
        if (z < _zMin) _zMin = z;
        if (z > _zMax) _zMax = z;
    }
    _px = sx / count; _py = sy / count; _pz = sz / count;

    const pivot = { x: _px, y: _py, z: _pz };

    // 2. LOD 0 — 10 K points (affichage immédiat, stride uniforme)
    const stride0 = Math.max(1, Math.floor(count / 10000));
    const lod0 = _buildBuffers(stride0);
    self.postMessage({ type: 'lod0', ...lod0, pivot, zMin: _zMin, zMax: _zMax },
        [lod0.positions.buffer, lod0.colors.buffer]);
    self.postMessage({ type: 'progress', percent: 15 });

    // 3. LOD 1 — maxDisplay points (décimation voxel)
    const stride1 = Math.max(1, Math.floor(count / maxDisplay));
    const lod1 = _buildBuffers(stride1);
    self.postMessage({ type: 'lod1', ...lod1, pivot, zMin: _zMin, zMax: _zMax },
        [lod1.positions.buffer, lod1.colors.buffer]);
    self.postMessage({ type: 'progress', percent: 50 });

    // 4. Octree complet (reste dans le worker)
    _buildOctree();
    self.postMessage({ type: 'progress', percent: 100 });
    self.postMessage({ type: 'ready', totalCount: count });
}

// ─── Construction des buffers geometry ───────────────────────────────────────
function _buildBuffers(lodStep) {
    const n = Math.ceil(_count / lodStep);
    const positions = new Float32Array(n * 3);
    const colors    = new Float32Array(n * 3);
    const zRange    = (_zMax - _zMin) || 1;

    let j = 0;
    for (let i = 0; i < _count; i += lodStep, j++) {
        const base = i * _stride;
        const x = _xyzBuf[base], y = _xyzBuf[base + 1], z = _xyzBuf[base + 2];
        positions[j * 3]     = x - _px;
        positions[j * 3 + 1] = y - _py;
        positions[j * 3 + 2] = z - _pz;

        if (_hasColors && _stride >= 6) {
            // RGB natif depuis le fichier source (valeurs [0,1])
            colors[j * 3]     = _xyzBuf[base + 3];
            colors[j * 3 + 1] = _xyzBuf[base + 4];
            colors[j * 3 + 2] = _xyzBuf[base + 5];
        } else {
            // Dégradé hauteur : bleu → cyan → vert → jaune → rouge
            const col = _heightColor(Math.max(0, Math.min(1, (z - _zMin) / zRange)));
            colors[j * 3] = col.r; colors[j * 3 + 1] = col.g; colors[j * 3 + 2] = col.b;
        }
    }
    return { positions, colors, count: j };
}

// Gradient bleu → cyan → vert → jaune → rouge
function _heightColor(t) {
    if (t < 0.25) { const s = t / 0.25;        return { r: 0, g: s * 0.8,       b: 1 }; }
    if (t < 0.50) { const s = (t-0.25)/0.25;   return { r: 0, g: 0.8+s*0.2,     b: 1-s }; }
    if (t < 0.75) { const s = (t-0.50)/0.25;   return { r: s, g: 1-s*0.3,       b: 0 }; }
    /*t<1*/        { const s = (t-0.75)/0.25;   return { r: 1, g: 0.7-s*0.7,     b: 0 }; }
}

// ─── Construction de l'Octree ─────────────────────────────────────────────────
function _buildOctree() {
    let lxMin = Infinity, lyMin = Infinity, lzMin = Infinity;
    let lxMax =-Infinity, lyMax =-Infinity, lzMax =-Infinity;

    for (let i = 0; i < _count; i++) {
        const base = i * _stride;
        const lx = _xyzBuf[base]     - _px;
        const ly = _xyzBuf[base + 1] - _py;
        const lz = _xyzBuf[base + 2] - _pz;
        if (lx < lxMin) lxMin = lx; if (lx > lxMax) lxMax = lx;
        if (ly < lyMin) lyMin = ly; if (ly > lyMax) lyMax = ly;
        if (lz < lzMin) lzMin = lz; if (lz > lzMax) lzMax = lz;
    }

    const half = Math.max(lxMax-lxMin, lyMax-lyMin, lzMax-lzMin) / 2 * 1.01;
    const cx = (lxMin+lxMax)/2, cy = (lyMin+lyMax)/2, cz = (lzMin+lzMax)/2;
    _octree = new OctreeNode(cx, cy, cz, half, 0);

    // Insertion par batch de 10K pour relâcher le CPU entre les passes
    const BATCH = 10000;
    let i = 0;
    function insertBatch() {
        const end = Math.min(i + BATCH, _count);
        for (; i < end; i++) {
            const base = i * _stride;
            const lx = _xyzBuf[base]     - _px;
            const ly = _xyzBuf[base + 1] - _py;
            const lz = _xyzBuf[base + 2] - _pz;
            _octree.insert(i, lx, ly, lz, 8, 64);
        }
        if (i < _count) {
            const pct = 50 + Math.round((i / _count) * 50);
            self.postMessage({ type: 'progress', percent: pct });
            setTimeout(insertBatch, 0);   // yield entre chaque batch
        }
    }
    insertBatch();
}

// ─── Picking ray → nearest point ─────────────────────────────────────────────
function handleQuery({ id, ox, oy, oz, dx, dy, dz, maxPerp2 }) {
    if (!_octree) { self.postMessage({ type: 'queryResult', id, idx: -1, point: null }); return; }
    const best = { dist2: maxPerp2, idx: -1 };
    _octree.nearestToRay(ox, oy, oz, dx, dy, dz, maxPerp2, best);
    const pt = best.idx >= 0
        ? {
            x: _xyzBuf[best.idx * _stride],
            y: _xyzBuf[best.idx * _stride + 1],
            z: _xyzBuf[best.idx * _stride + 2]
          }
        : null;
    self.postMessage({ type: 'queryResult', id, idx: best.idx, point: pt });
}
