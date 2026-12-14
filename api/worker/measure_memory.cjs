/** Load the complete bundled catalogue in the Worker's pinned Pyodide runtime.
 * npm install --prefix /tmp/modelspec-memory pyodide@0.28.3
 * NODE_PATH=/tmp/modelspec-memory/node_modules node --expose-gc api/worker/measure_memory.cjs BUNDLE
 * Use a synthetic signing key when generating the measurement bundle.
 * Prints only byte counts. No model, benchmark or price rows reach stdout.
 */
const fs = require('node:fs');
const path = require('node:path');

function assessMemory(result, { limitMiB = 120, baseline = null } = {}) {
  if (!Number.isFinite(result.steady_bytes) || result.steady_bytes <= 0) {
    throw new Error('probe result has no valid steady memory count');
  }
  if (!Number.isFinite(limitMiB) || limitMiB <= 0 || limitMiB > 120) {
    throw new Error('memory limit must be positive and cannot exceed 120 MiB');
  }
  const period = result.period ?? 'current';
  if (!['current', 'successor'].includes(period)) throw new Error('invalid memory probe period');
  const warnings = [];
  if (baseline !== null) {
    if (!Number.isFinite(baseline.steady_bytes) || baseline.steady_bytes <= 0) {
      throw new Error('baseline has no valid steady memory count');
    }
    if ((baseline.period ?? 'current') !== period) {
      throw new Error('memory baseline period does not match the probe period');
    }
    if (result.steady_bytes - baseline.steady_bytes > 1048576) {
      warnings.push(`Steady memory increased by more than 1 MiB versus main (${((result.steady_bytes - baseline.steady_bytes) / 1048576).toFixed(2)} MiB)`);
    }
  }
  const headroom = heapHeadroom(result, limitMiB);
  if (headroom.warn) {
    warnings.push(`Next wasm heap step would take steady memory to ${(headroom.steppedSteadyBytes / 1048576).toFixed(2)} MiB, over ${limitMiB} MiB, with a live-object margin of ${(headroom.marginBytes / 1048576).toFixed(2)} MiB (under ${MARGIN_WARN_MIB} MiB)`);
  }
  return { passed: result.steady_bytes <= limitMiB * 1048576, warnings, headroom };
}

// Pyodide's Emscripten heap grows geometrically, about 20% per step, in 64 KiB
// pages. The step size is a documented estimate (Emscripten's default
// MEMORY_GROWTH_GEOMETRIC_STEP of 0.2), not read from Pyodide internals.
const GROWTH_FACTOR = 1.2;
const WASM_PAGE = 65536;
const MARGIN_WARN_MIB = 8;

// The allocator break, or null when it cannot be read. Never throws.
function readHeapBreak(module) {
  let brk = null;
  try { if (typeof module._sbrk === 'function') brk = module._sbrk(0) >>> 0; } catch { brk = null; }
  return brk;
}

function nextHeapStep(wasmBytes) {
  return Math.ceil(wasmBytes * GROWTH_FACTOR / WASM_PAGE) * WASM_PAGE;
}

// marginBytes: the room left in the current heap before it must grow (heap size
// minus the allocator break), measured by the probe. When the probe could not
// measure it the margin is unknown (null) and no warning is given.
function heapHeadroom(result, limitMiB) {
  if (!Number.isFinite(result.wasm_bytes) || result.wasm_bytes <= 0) return { warn: false };
  const nextBytes = nextHeapStep(result.wasm_bytes);
  const stepBytes = nextBytes - result.wasm_bytes;
  const marginBytes = Number.isFinite(result.heap_margin_bytes) ? Math.max(0, result.heap_margin_bytes) : null;
  const steppedSteadyBytes = result.steady_bytes + stepBytes;
  return { warn: marginBytes !== null && steppedSteadyBytes > limitMiB * 1048576 && marginBytes < MARGIN_WARN_MIB * 1048576,
    wasmBytes: result.wasm_bytes, nextHeapBytes: nextBytes, stepBytes, marginBytes, steppedSteadyBytes };
}

function resolveR2Catalogue(r2Dir) {
  const root = path.resolve(r2Dir);
  if (!fs.existsSync(root) || !fs.statSync(root).isDirectory()) {
    throw new Error(`--r2-dir does not exist: ${r2Dir}`);
  }
  const directManifest = path.join(root, 'manifest.json');
  if (fs.existsSync(directManifest)) {
    const manifest = JSON.parse(fs.readFileSync(directManifest, 'utf8'));
    if (!manifest.version) throw new Error('R2 manifest.json is missing version');
    return { mountRoot: root, mountPoint: `/r2/catalogue/${manifest.version}`, version: String(manifest.version) };
  }
  const prefixDir = path.join(root, 'catalogue');
  if (!fs.existsSync(prefixDir) || !fs.statSync(prefixDir).isDirectory()) {
    throw new Error(`--r2-dir has neither manifest.json nor catalogue/: ${r2Dir}`);
  }
  const versions = fs.readdirSync(prefixDir).filter(name =>
    fs.existsSync(path.join(prefixDir, name, 'manifest.json')),
  );
  if (versions.length !== 1) {
    throw new Error(`--r2-dir must contain exactly one catalogue/<version>/manifest.json (found ${versions.length})`);
  }
  const manifest = JSON.parse(fs.readFileSync(path.join(prefixDir, versions[0], 'manifest.json'), 'utf8'));
  return { mountRoot: root, mountPoint: '/r2', version: String(manifest.version || versions[0]) };
}

async function main() {
  const { parseArgs } = require('node:util');
  const { values, positionals } = parseArgs({ allowPositionals: true, options: {
    'limit-mib': { type: 'string', default: '120' },
    baseline: { type: 'string' }, output: { type: 'string' },
    'r2-dir': { type: 'string' },
    attribute: { type: 'boolean', default: false },
    successor: { type: 'boolean', default: false },
    'measure-only': { type: 'boolean', default: false },
  } });
  if (positionals.length !== 1) throw new Error('provide one Worker bundle directory');
  const limitMiB = Number(values['limit-mib']);
  const period = values.successor ? 'successor' : 'current';
  const baseline = values.baseline ? JSON.parse(fs.readFileSync(values.baseline, 'utf8')) : null;
  const r2Catalogue = values['r2-dir'] ? resolveR2Catalogue(values['r2-dir']) : null;
  assessMemory({ steady_bytes: 1, period }, { limitMiB, baseline });
  const { loadPyodide } = require('pyodide');
  const bundle = path.resolve(positionals[0]);
  const py = await loadPyodide({ indexURL: path.dirname(require.resolve('pyodide')) + '/', packageBaseUrl: 'https://cdn.jsdelivr.net/pyodide/v0.28.3/full/', packageCacheDir: path.join(path.dirname(require.resolve('pyodide')), 'packages') });
  await py.loadPackage(['pydantic', 'pyyaml']);
  function copy(dir, target) {
    py.FS.mkdirTree(target);
    for (const name of fs.readdirSync(dir)) {
      if (name === '__pycache__') continue;
      const source = path.join(dir, name), dest = target + '/' + name;
      if (fs.statSync(source).isDirectory()) copy(source, dest);
      // Transfer the buffer into MEMFS instead of retaining a second file copy.
      else py.FS.writeFile(dest, fs.readFileSync(source), { canOwn: true });
    }
  }
  copy(bundle, '/bundle');
  if (r2Catalogue) {
    py.FS.mkdirTree(r2Catalogue.mountPoint);
    if (py.FS.filesystems && py.FS.filesystems.NODEFS) {
      py.FS.mount(py.FS.filesystems.NODEFS, { root: r2Catalogue.mountRoot }, r2Catalogue.mountPoint);
    } else {
      copy(r2Catalogue.mountRoot, r2Catalogue.mountPoint);
    }
  }
  py.globals.set("verification_key", process.env.MODELSPEC_SNAPSHOT_KEY || "model247-memory-fixture-key");
  py.globals.set('probe_successor', values.successor);
  py.globals.set('r2_root', r2Catalogue ? '/r2' : '');
  py.globals.set('r2_version', r2Catalogue ? r2Catalogue.version : '');
  if (!global.gc) throw new Error('probe requires --expose-gc');
  // Package/runtime setup precedes the Worker measurement. Release its
  // unreachable V8 temporaries before sampling imports and real requests.
  // Do not collect between those requests: all Worker caches remain resident.
  global.gc();
  const before = py._module.HEAPU8.buffer.byteLength;
  let peak = 0, wasmPeak = before;
  const stages = [];
  const recordPeak = () => {
    const usage = process.memoryUsage();
    peak = Math.max(peak, usage.heapUsed + usage.external);
    wasmPeak = Math.max(wasmPeak, py._module.HEAPU8.buffer.byteLength);
  };
  py.globals.set('record_peak', recordPeak);
  py.globals.set('record_stage', name => {
    const usage = process.memoryUsage();
    stages.push({ name, bytes: usage.heapUsed + usage.external,
      wasm_bytes: py._module.HEAPU8.buffer.byteLength });
  });
  const sampling = setInterval(recordPeak, 5);
  try {
    await py.runPythonAsync(`import hashlib, json, os, sys, types
sys.path.insert(0, '/bundle')
async def no_network(*args, **kwargs):
    raise AssertionError('bundle probe attempted a network request')
class Response:
    def __init__(self, body, status=200, headers=None):
        self.body, self.status, self.headers = body, status, headers or {}
class Headers(dict):
    def get(self, key, default=None):
        return super().get(key.lower(), default)
class Request:
    def __init__(self, method, path, payload=None):
        self.method, self.url = method, 'https://api.modelspec.dev' + path
        self.headers = Headers({'origin': 'https://modelspec.dev'})
        self.payload = json.dumps(payload) if payload else ''
    async def text(self):
        return self.payload
class LocalR2Object:
    def __init__(self, payload):
        self._payload = payload
        self.httpEtag = hashlib.sha256(payload).hexdigest()
    async def arrayBuffer(self):
        return self._payload
class LocalR2Bucket:
    def __init__(self, root, *, remap=None):
        self._root = root
        self._remap = remap or {}
    async def get(self, key):
        mapped = self._remap.get(key, key)
        target = os.path.join(self._root, mapped)
        if not os.path.isfile(target):
            return None
        with open(target, 'rb') as handle:
            return LocalR2Object(handle.read())
sys.modules['js'] = types.SimpleNamespace(fetch=no_network)
sys.modules['workers'] = types.SimpleNamespace(Response=Response, WorkerEntrypoint=type('WorkerEntrypoint', (), {}))
record_stage('before_worker_import')
if not r2_root:
    import bundled_data, entry
else:
    assert not os.path.exists('/bundle/bundled_data.py'), 'R2 probe expects a bundle without bundled_data.py'
    import entry, entry_exports, catalogue_store
    catalogue_store.clear_cache()
record_stage('after_worker_import')
worker = entry.Default()
if not r2_root:
    worker.env = types.SimpleNamespace(MODELSPEC_SNAPSHOT_KEY=verification_key, BUILD_COMMIT='memory-probe')
else:
    worker.env = types.SimpleNamespace(
        MODELSPEC_SNAPSHOT_KEY=verification_key,
        BUILD_COMMIT='memory-probe',
        CATALOGUE=LocalR2Bucket(r2_root),
        CATALOGUE_VERSION=r2_version,
    )
    entry._catalogue_env = worker.env
if probe_successor:
    from datetime import UTC, datetime
    try:
        import decision.snapshot_loader as snapshot_runtime
    except ModuleNotFoundError:
        import decision.snapshot as snapshot_runtime
    if not r2_root:
        probe_boundary = entry._bundled_decision_snapshot.valid_until
        probe_previous_id = entry._bundled_decision_snapshot.snapshot_id
    else:
        current_snap = await entry._decision_holder("https://modelspec.dev").current(verification_key)
        probe_boundary = current_snap.valid_until
        probe_previous_id = current_snap.snapshot_id
        del current_snap
        entry._decision_holders.clear()
        catalogue_store.clear_cache()
        prefix = f"catalogue/{r2_version}/decision/"
        worker.env.CATALOGUE = LocalR2Bucket(r2_root, remap={
            prefix + "snapshot.json.gz.gz": prefix + "snapshot-successor.json.gz.gz",
            prefix + "vocabulary.json.gz": prefix + "vocabulary-successor.json.gz",
        })
    assert probe_boundary is not None, 'successor probe requires a bounded current snapshot'
    class BoundaryClock(datetime):
        @classmethod
        def now(cls, tz=None):
            instant = datetime.combine(probe_boundary, datetime.min.time(), tzinfo=UTC)
            return instant.astimezone(tz) if tz is not None else instant.replace(tzinfo=None)
    snapshot_runtime.datetime = BoundaryClock
    entry._decision_holder("https://modelspec.dev")._today = lambda: probe_boundary
# The real request loads and retains the complete signed corpus, including archive.
response = await worker.fetch(Request('POST', '/v1/decide', {'spec_version':1, 'snapshot':'latest', 'optimize': {'max':'gpqa_diamond'}, 'limit':1, 'explain':'none'}))
assert response.status == 200
held = entry._decision_holder("https://modelspec.dev").snapshot
assert len(held._corpus_sections) == 2
if probe_successor:
    assert held.snapshot_id != probe_previous_id, 'successor probe still serves the current period'
    assert held.signature_verified
    assert json.loads(response.body)['snapshot'] == held.snapshot_id
    assert response.headers['x-modelspec-snapshot'] == held.snapshot_id
record_peak()
record_stage('after_decide')
if r2_root:
    vocab_pair = await entry_exports.read_vocabulary(entry._MOD, 'https://modelspec.dev', env=worker.env)
    assert vocab_pair is not None, 'R2 catalogue is missing decision vocabulary'
    entry._bundled_vocabulary, entry._bundled_vocabulary_text = vocab_pair
    entry._has_bundled_data = lambda: True
    del vocab_pair
response = await worker.fetch(Request('GET', '/v1/vocabulary'))
assert response.status == 200
if probe_successor:
    assert json.loads(response.body)['snapshot'] == held.snapshot_id
record_peak()
record_stage('after_vocabulary')
response = await worker.fetch(Request('POST', '/v1/rank', {'use_case': 'coding', 'limit': 100}))
assert response.status == 200
assert json.loads(response.body)['result']
record_peak()
record_stage('after_rank')
response = await worker.fetch(Request('POST', '/v1/policy-check', {'policy': {'commercial_use': {'required': True}}}))
assert response.status == 200
assert entry._policy_cache['catalogue'] is not None
if r2_root:
    assert 'bundled_data' not in sys.modules
record_peak()
record_stage('after_policy_check')
`);
  } finally {
    clearInterval(sampling);
  }
  recordPeak();
  // One collection after all requests gives the retained V8 memory. Wasm
  // allocation is counted in full; Node reports that buffer in external.
  global.gc();
  const live = process.memoryUsage();
  const wasm = py._module.HEAPU8.buffer.byteLength;
  const liveNonWasm = live.heapUsed + Math.max(0, live.external - wasm);
  const steady = wasm + liveNonWasm;
  // Allocator break: the heap beyond it is the margin before the next growth.
  const brk = readHeapBreak(py._module);
  const result = { runtime: 'Pyodide 0.28.3', mode: r2Catalogue ? 'r2' : 'bundled', period, before_bytes: before,
    heap_margin_bytes: brk !== null && brk <= wasm ? wasm - brk : null,
    peak_bytes: peak, peak_mib: peak / 1048576,
    wasm_peak_bytes: wasmPeak, wasm_peak_mib: wasmPeak / 1048576,
    steady_bytes: steady, steady_mib: steady / 1048576,
    live_non_wasm_bytes: liveNonWasm, wasm_bytes: wasm,
    requests: ['POST /v1/decide', 'GET /v1/vocabulary', 'POST /v1/rank', 'POST /v1/policy-check'], limit_bytes: limitMiB * 1048576, peak_warning_bytes: 112 * 1048576, stages };
  if (values.attribute) {
    // This traversal allocates bookkeeping memory, so run it only after the
    // gate sample. Category sizes overlap and describe Python objects, not RSS.
    result.attribution = JSON.parse(await py.runPythonAsync(`
def deep_bytes(value, seen=None):
    seen = set() if seen is None else seen
    root = value
    total = 0
    stack = [root]
    while stack:
        current = stack.pop()
        identity = id(current)
        if identity in seen or isinstance(current, (type, types.ModuleType, types.FunctionType, types.BuiltinFunctionType, types.BuiltinMethodType, types.MethodType)):
            continue
        seen.add(identity)
        total += sys.getsizeof(current)
        if isinstance(current, (dict, types.MappingProxyType)):
            stack.extend(current.keys())
            stack.extend(current.values())
        elif isinstance(current, (list, tuple, set, frozenset)):
            stack.extend(current)
        try:
            instance_dict = vars(current)
        except TypeError:
            instance_dict = None
        if isinstance(instance_dict, (dict, types.MappingProxyType)) and instance_dict is not current:
            stack.append(instance_dict)
        for cls in type(current).__mro__:
            slots = getattr(cls, '__slots__', ())
            if isinstance(slots, str):
                slots = (slots,)
            if not isinstance(slots, tuple):
                try:
                    slots = tuple(slots)
                except TypeError:
                    continue
            for slot in slots:
                if not isinstance(slot, str) or slot in {'__dict__', '__weakref__'}:
                    continue
                if not hasattr(current, slot):
                    continue
                stack.append(getattr(current, slot))
    return total
snapshots = [value for value in (held, getattr(entry, '_bundled_decision_successor', None)) if value is not None]
details = []
for snapshot in snapshots:
    table = snapshot._record_table or {}
    fields = table.get('fields', [])
    # The streaming loader packs rows as shifted positions (MODEL-417).
    rows = [row if isinstance(row, list) else [None if p == 0 else p - 1 for p in row]
            for row in table.get('rows', {}).values()]
    verification_positions = {position for row in rows
                              for field, position in zip(fields, row)
                              if field and field[0] == 'verification' and position is not None}
    details.append({
        'snapshot_index_bytes': deep_bytes(vars(snapshot)),
        'provenance_table_bytes': deep_bytes(table),
        'provenance_fields': len(fields),
        'provenance_rows': len(table.get('rows', {})),
        'provenance_slots': sum(len(row) for row in table.get('rows', {}).values()),
        'verification_value_bytes': sum(sys.getsizeof(table['values'][i]) for i in verification_positions),
        'sources_bytes': deep_bytes(snapshot._sources),
        'hardware_fit_bytes': deep_bytes(getattr(snapshot, '_hardware_fit', None)),
        'hardware_provenance_bytes': deep_bytes(getattr(snapshot, '_hardware_fit_record_table', None)),
    })
# The process_rss label names a quantity the output does not carry.
json.dumps({'kind': 'python_retained_graph_bytes', 'categories_overlap': True, 'distinct_from': ['wasm_bytes', 'steady_bytes', 'process_rss'], 'snapshots': details, 'vocabulary_bytes': deep_bytes([
    getattr(entry, '_bundled_vocabulary', None), getattr(entry, '_bundled_vocabulary_text', None),
    getattr(entry, '_bundled_successor_vocabulary', None), getattr(entry, '_bundled_successor_vocabulary_text', None),
])})
`));
  }
  const assessment = assessMemory(result, { limitMiB, baseline });
  if (values.output) fs.writeFileSync(values.output, JSON.stringify(result) + '\n');
  if (process.env.GITHUB_STEP_SUMMARY) {
    fs.appendFileSync(process.env.GITHUB_STEP_SUMMARY,
      `${values.output ? path.basename(values.output) : 'Worker'} (${period}): ${result.steady_mib.toFixed(2)} MiB steady; limit ${limitMiB} MiB.\n\n`);
  }
  const headroom = assessment.headroom;
  const mib = bytes => (bytes / 1048576).toFixed(2);
  if (headroom.wasmBytes !== undefined) {
    console.log(`headroom: steady ${mib(result.steady_bytes)} MiB; wasm heap ${mib(headroom.wasmBytes)} MiB; next step to ${mib(headroom.nextHeapBytes)} MiB (+${mib(headroom.stepBytes)} MiB, estimated at 20%); live-object margin ${headroom.marginBytes === null ? 'unknown' : mib(headroom.marginBytes) + ' MiB'}`);
  }
  console.log(JSON.stringify(result));
  if (peak > result.peak_warning_bytes) console.warn('::warning::Memory probe noisy peak exceeds 112 MiB');
  for (const warning of assessment.warnings) console.warn(`::warning::${warning}`);
  if (!assessment.passed && !values['measure-only']) {
    console.error(`::error::Steady memory exceeds ${limitMiB} MiB`);
    process.exitCode = 1;
  }
}

module.exports = { assessMemory, heapHeadroom, nextHeapStep, readHeapBreak, resolveR2Catalogue };
if (require.main === module) {
  main().catch(error => { console.error('Memory probe failed:', error.name); process.exitCode = 1; });
}
