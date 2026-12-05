"""sdem desnre — puts a made-up SDEM workspace on your own page of the DESNRE site, as a 3D view.

    sdem desnre login                    once: paste a token from desnre.vercel.app/account (kept in your Keychain)
    sdem desnre create <workspace>       check it, build the 3D model, send it as a draft — not public; opens the preview
    sdem desnre publish <workspace>      make it live on your page: desnre.vercel.app/u/<you>/<name>
    sdem desnre pull <workspace>         bring the changes applied on the workbench into the workspace (stops on a conflict)
    sdem desnre list | whoami | remove <workspace> | logout

The first SDEM extension (SDEM's docs/design/sdem-extensions-spec.md, EXT-01…EXT-15; the DESNRE site's
docs/desnre-publish-design.md and desnre-accounts-design.md). Installed next to SDEM (pip install), it runs as `sdem desnre …`;
on its own as `sdem-desnre …`. It uses SDEM only through its command line with --json and the workspace files — never SDEM's
code. The first `create` of a workspace asks you to confirm it is made-up data, and records who said so. Your token comes from
the environment (DESNRE_TOKEN) or, on a Mac, the Keychain. The hero page is the site owner's (--hero). Standard library only.
"""
import argparse, contextlib, datetime, json, math, os, re, shlex, shutil, subprocess, sys, tempfile, urllib.error, urllib.request, webbrowser
from pathlib import Path

HERE = Path(__file__).resolve().parent
MANIFEST = json.loads((HERE / 'sdem-extension.json').read_text(encoding='utf-8'))
SCHEMA = json.loads((HERE / 'desnre-model.schema.json').read_text(encoding='utf-8'))
GENERATOR = f"sdem-desnre {MANIFEST['version']}"
SITE = os.environ.get('DESNRE_SITE', 'https://desnre.vercel.app')
MARK = Path('extensions') / 'desnre.json'
NAME = re.compile(SCHEMA['properties']['name']['pattern'])
MAX_BYTES = 4_000_000   # DP-10, DW-41: the 3D model and its workspace together


class PublishError(Exception):
    """Why the workspace cannot be published — said plainly, never half-done."""


# ---------- SDEM, through its public command line only (EXT-02, EXT-03) ----------

def sdem_command(ws=None):
    """How to run SDEM: $SDEM_CMD; else the `sdem` beside this Python; else `sdem` on the PATH; else `python -m sdem` from an SDEM checkout above the workspace."""
    if os.environ.get('SDEM_CMD'):
        return shlex.split(os.environ['SDEM_CMD']), {}
    beside = shutil.which('sdem', path=str(Path(sys.executable).parent))   # installed next to SDEM (the same environment): that SDEM
    if beside:
        return [beside], {}
    if shutil.which('sdem'):
        return ['sdem'], {}
    root = next((p for p in [Path(ws or '.').resolve(), *Path(ws or '.').resolve().parents] if (p / 'sdem' / '__init__.py').exists()), None)
    if not root:
        raise PublishError('SDEM is not installed (pip install sdem), and no SDEM checkout was found above the workspace — or set SDEM_CMD')
    return [sys.executable, '-m', 'sdem'], {'PYTHONPATH': str(root) + os.pathsep + os.environ.get('PYTHONPATH', '')}


def run_sdem(ws, args):
    cmd, env = sdem_command(ws)
    return subprocess.run(cmd + args, capture_output=True, text=True, env={**os.environ, **env}, timeout=300)


def version_tuple(v):
    return tuple(int(x) for x in re.findall(r'\d+', v)[:3])


def in_range(v, spec):
    """'>=0.18,<0.19' — every clause must hold."""
    for clause in spec.split(','):
        op, want = re.match(r'\s*(>=|<=|==|<|>)\s*([\d.]+)', clause).groups()
        a, b = version_tuple(v), version_tuple(want)
        b = b + (0,) * (len(a) - len(b))
        if not {'>=': a >= b, '<=': a <= b, '==': a == b, '<': a < b, '>': a > b}[op]:
            return False
    return True


def sdem_version(ws):
    r = run_sdem(ws, ['--version'])
    m = re.search(r'(\d+\.\d+\.\d+(?:\.dev\d+)?)', r.stdout + r.stderr)   # a development build keeps its .devN (UF-03)
    if r.returncode != 0 or not m:
        raise PublishError(f'could not read SDEM\'s version: {(r.stderr or r.stdout).strip()[-200:]}')
    return m.group(1)


def metamodel_version(ws):
    found = set()
    if is_020(ws):   # MIP-04: a design in 0.20's form — its own layer files, as SDEM names them
        from sdem import api
        files = [f"{x['id']}.json" for x in (getattr(api, 'layers_in_use', lambda w: None)(ws) or [])]
    else: files = FILES
    for f in files:
        with open(os.path.join(ws, f), encoding='utf-8') as fh:
            found.add(json.load(fh).get('metamodel_version', ''))
    if len(found) != 1 or not next(iter(found)):
        raise PublishError(f'the layer files do not name one metamodel version: {sorted(found)}')
    return found.pop()


# ---------- the gates (DP-01, DP-02) ----------

def read_mark(ws):
    p = Path(ws) / MARK
    try:
        m = json.loads(p.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        raise PublishError(f'{p} is missing — a person marks a made-up workspace with: sdem-desnre mark {ws} --by "<name>" --synthetic (EXT-11)')
    if m.get('data') != 'synthetic' or not m.get('marked_by'):
        raise PublishError(f'{p} does not say "data": "synthetic" with who marked it — only made-up workspaces go on the public site (EXT-10)')
    return m


def gates(ws, need_mark=True):
    """Everything that must hold before a model is built: SDEM and metamodel versions, the synthetic mark, a clean check."""
    v = sdem_version(ws)
    if not in_range(v, MANIFEST['sdem']):
        raise PublishError(f"SDEM {v} is outside the versions this extension supports ({MANIFEST['sdem']}) — update sdem-desnre (EXT-04)")
    mm = metamodel_version(ws)
    if not in_range(mm, MANIFEST['metamodel']):
        raise PublishError(f"metamodel {mm} is outside the versions this extension supports ({MANIFEST['metamodel']}) (EXT-04)")
    if need_mark: read_mark(ws)
    r = run_sdem(ws, ['check', '--workspace', str(ws), '--json'])
    try:
        c = json.loads(r.stdout)
    except ValueError:
        raise PublishError(f'sdem check gave no JSON: {(r.stderr or r.stdout).strip()[-300:]}')
    if not c.get('ok'):
        errs = [f'{k}: {e}' for k, v in (c.get('report') or {}).items() for e in v][:5]
        raise PublishError('sdem check found errors — fix them first (EXT-09):\n  ' + '\n  '.join(errs))
    return v, mm


# ---------- the model's format (DP-04): a small validator for the schema's keywords ----------

def validate(value, schema=SCHEMA, at='model'):
    errs = []
    t = schema.get('type')
    types = {'object': dict, 'array': list, 'string': str, 'number': (int, float), 'integer': int}
    if t and not (isinstance(value, types[t]) and not (t in ('number', 'integer') and isinstance(value, bool))):
        return [f'{at}: should be {t}']
    if 'const' in schema and value != schema['const']:
        errs.append(f'{at}: should be {schema["const"]!r}')
    if 'pattern' in schema and isinstance(value, str) and not re.search(schema['pattern'], value):
        errs.append(f'{at}: does not match {schema["pattern"]}')
    if isinstance(value, list):
        if len(value) < schema.get('minItems', 0): errs.append(f'{at}: needs at least {schema["minItems"]} item(s)')
        if len(value) > schema.get('maxItems', 10**9): errs.append(f'{at}: at most {schema["maxItems"]} item(s)')
        if 'items' in schema:
            for i, x in enumerate(value):
                errs += validate(x, schema['items'], f'{at}[{i}]')
                if len(errs) > 20: break
    if isinstance(value, dict):
        errs += [f'{at}: {k} is missing' for k in schema.get('required', []) if k not in value]
        for k, s in schema.get('properties', {}).items():
            if k in value: errs += validate(value[k], s, f'{at}.{k}')
    if at == 'model' and not errs:   # every edge joins two nodes
        n = len(value['nodes'])
        errs += [f'model.edges[{i}]: names a node that is not there' for i, e in enumerate(value['edges']) if not (0 <= e[0] < n and 0 <= e[1] < n)][:5]
    return errs


FILES = ['a1-business.json', 'a2-service-domain.json', 'a3-application.json', 'a4-technology.json']

# record type -> shape key in the page's SH table
SHAPE = {
    'A1.BusinessCapability': 'cap', 'A1.ValueStream': 'proc', 'A1.ValueStreamStage': 'proc',
    'A1.BusinessProcess': 'proc', 'A1.BusinessActivity': 'proc', 'A1.BusinessObject': 'doc',
    'A1.BusinessRole': 'role',
    'A2.BusinessDomain': 'obj', 'A2.ServiceDomain': 'svc', 'A2.AssetType': 'obj',
    'A2.FunctionalPattern': 'art', 'A2.ControlRecord': 'doc', 'A2.BehaviorQualifier': 'art',
    'A2.ServiceGroup': 'obj', 'A2.ServiceOperation': 'op', 'A2.BusinessScenario': 'proc',
    'A2.BusinessObject': 'doc', 'A2.BusinessObjectAttribute': 'tbl',
    'A3.ApplicationComponent': 'comp', 'A3.ApplicationService': 'rbox', 'A3.ApplicationInterface': 'dep',
    'A3.APIOperation': 'api', 'A3.DataEntity': 'tbl', 'A3.Event': 'evt',
    'A4.SystemSoftware': 'node', 'A4.TechnologyService': 'rbox', 'A4.DeploymentEnvironment': 'obj',
    'A4.Deployment': 'dep', 'A4.CommunicationNetwork': 'net', 'A4.Artifact': 'img',
    # metamodel 0.15.0–0.17.0 (SDEM 0.19): the new kinds; a data entity's fields and a location are not drawn (SDEM's layouts leave them out)
    'A1.BusinessEvent': 'evt', 'A1.Product': 'obj', 'A1.BusinessInterface': 'dep', 'A1.BusinessActor': 'role', 'A1.BusinessService': 'rbox',
    'A1.BusinessRequirement': 'doc', 'A3.ApplicationFunction': 'proc', 'A3.SolutionBuildingBlock': 'obj',
    'A4.Node': 'node', 'A4.Device': 'node', 'A4.Path': 'net', 'A4.TechnologyInterface': 'dep',
}
DATABASE = re.compile(r'postgres|mysql|oracle|sql server|database|\bdb\b', re.I)   # system software drawn as a database

# zones per layer: (label, [types], x0, z0, x1, z1) on the 6 x 6 plate (-3..3)
ZONES = [
    [('Capabilities', ['A1.BusinessCapability'], -2.8, -2.7, -0.9, -1.2),
     ('Value stream', ['A1.ValueStream', 'A1.ValueStreamStage'], -0.6, -2.7, 2.8, -1.2),
     ('Processes', ['A1.BusinessProcess', 'A1.BusinessActivity'], -2.8, -0.9, 2.8, 1.0),
     ('Actors', ['A1.BusinessRole'], -2.8, 1.3, -0.9, 2.7),
     ('Information', ['A1.BusinessObject'], -0.6, 1.3, 2.8, 2.7)],
    [('Service domains', ['A2.BusinessDomain', 'A2.ServiceDomain'], -2.8, -2.7, 2.8, -1.7),
     ('Asset types and patterns', ['A2.AssetType', 'A2.FunctionalPattern'], -2.8, -1.4, 0.0, 0.0),
     ('Control record', ['A2.ControlRecord', 'A2.BehaviorQualifier'], 0.3, -1.4, 2.8, 0.0),
     ('Operations', ['A2.ServiceGroup', 'A2.ServiceOperation'], -2.8, 0.3, 0.9, 2.7),
     ('Scenario and objects', ['A2.BusinessScenario', 'A2.BusinessObject', 'A2.BusinessObjectAttribute'], 1.2, 0.3, 2.8, 2.7)],
    [('Components', ['A3.ApplicationComponent'], -2.8, -2.7, 2.8, -1.6),
     ('Service and interface', ['A3.ApplicationService', 'A3.ApplicationInterface'], -2.8, -1.3, -0.9, 0.2),
     ('APIs', ['A3.APIOperation'], -0.6, -1.3, 2.8, 0.9),
     ('Data and events', ['A3.DataEntity', 'A3.Event'], -2.8, 1.2, 2.8, 2.7)],
    [('Platforms', ['A4.SystemSoftware'], -2.8, -2.7, 0.4, -1.3),
     ('Technology services', ['A4.TechnologyService'], 0.7, -2.7, 2.8, -1.3),
     ('Environments and deployments', ['A4.DeploymentEnvironment', 'A4.Deployment'], -2.8, -1.0, 2.8, 0.9),
     ('Network and artifacts', ['A4.CommunicationNetwork', 'A4.Artifact'], -2.8, 1.2, 2.8, 2.7)],
]
LAYER = {'A1': 0, 'A2': 1, 'A3': 2, 'A4': 3}
SHOWN = ('approved', 'proposed')   # mapping statuses drawn: approved solid, proposed dashed; others (rejected, superseded …) left out


def readable(t):
    s = re.sub(r'(?<=[a-z])(?=[A-Z])', ' ', t.split('.', 1)[1]).replace('A P I', 'API')
    return s[0] + s[1:].lower()


PLATFORMS = ('A4.Node', 'A4.Device', 'A4.SystemSoftware')
HOSTED_KINDS = ('assignment', 'composition', 'aggregation')


def sdem_containment(ws, layer):
    """A1–A3 drawn by what owns what (`sdem layout --layer <L> --json`). None if SDEM has no hierarchy for the layer: then it is grouped by record type."""
    r = run_sdem(ws, ['layout', '--layer', layer, '--workspace', str(ws), '--json'])
    return json.loads(r.stdout) if r.returncode == 0 and r.stdout.strip().startswith('{') else None


def sdem_layout(ws, environment):
    """A4 by its network zones (`sdem zones --layout --json`). Coordinates come as fractions of the plate."""
    r = run_sdem(ws, ['zones', '--layout', '--headings', '--environment', environment or 'all', '--workspace', str(ws), '--json'])   # SDEM 0.19: networks in their zone's heading (ZL-03)
    if r.returncode != 0 and '--headings' in (r.stderr or ''):   # SDEM 0.18 has no --headings: the old layout, networks handled here
        r = run_sdem(ws, ['zones', '--layout', '--environment', environment or 'all', '--workspace', str(ws), '--json'])
    if r.returncode != 0:
        raise PublishError(f"sdem zones --layout failed: {(r.stderr or r.stdout).strip()[-400:]} — A4 needs network zones")
    return json.loads(r.stdout)


X0, X1, Z0, Z1 = -2.8, 2.8, -2.7, 2.7   # the A4 plate in the hero's units
def plate(fx, fz): return X0 + fx * (X1 - X0), Z0 + fz * (Z1 - Z0)


def build(ws, scale, topology=True, environment='production'):
    nodes, idx, rtype, inner, implied = [], {}, {}, [], set()
    dropped = set(); zone_links = []; zone_links_by_layer = {}; laid_out = set(); fits = []
    zones = [[[z[0], z[2], z[3], z[4], z[5]] for z in ZONES[l]] for l in range(4)]
    for l, f in enumerate(FILES):
        with open(os.path.join(ws, f), encoding='utf-8') as fh:
            d = json.load(fh)
        recs = d.get('instances', [])
        cl = sdem_containment(ws, 'A' + str(l + 1)) if topology and l in (0, 1, 2) else None
        if cl:   # A1–A3 by what owns what (SDEM's containment layout) — A2 first: BIAN's service landscape
            zones[l] = [[z['label'], *[round(c, 3) for c in (*plate(z['rect'][0], z['rect'][1]), *plate(z['rect'][2], z['rect'][3]))], z['id'], z['part_of']] for z in cl['zones']]
            if cl.get('strip'):
                q = cl['strip']['rect']; zones[l].append([cl['strip']['label'], *[round(c, 3) for c in (*plate(q[0], q[1]), *plate(q[2], q[3]))]])
            for sh in cl['shapes']:
                k = SHAPE.get(sh['type'], 'obj')
                x, z = plate(*sh['at'])
                idx[sh['id']] = len(nodes); rtype[sh['id']] = sh['type']
                nodes.append([sh['id'], sh['name'], l, round(x, 3), round(z, 3), k, readable(sh['type'])] + ([sh['zone']] if sh['zone'] else []))
            inner += [(x['source'], x['target'], 2, x['kind'], 2 if x['shown_by'] == 'position' else 0) for x in cl['links']]   # 2: a faint "part of" line — nesting shown as a line too (the owner, 2026-11-15)
            zone_links_by_layer[l] = [[c['from'], c['to']] for c in cl['connections']]
            fits.append(cl.get('fit', 1) or 1)   # SDEM sized the layer for full-size shapes; when it could not fit them, the shapes are drawn smaller
            laid_out.add(l)
            continue
        if l == 3 and topology:   # A4 laid out by SDEM's deployment-zones viewpoint (one environment; default production)
            lay = sdem_layout(ws, environment)
            dropped = set(lay['left_out'])
            zones[3] = [[z['label'], *[round(c, 3) for c in (*plate(z['rect'][0], z['rect'][1]), *plate(z['rect'][2], z['rect'][3]))], z['id'], z['part_of']] for z in lay['zones']]
            zones[3] += [[f"runs on {g['platform']}", *[round(c, 3) for c in (*plate(g['rect'][0], g['rect'][1]), *plate(g['rect'][2], g['rect'][3]))]] for g in lay['runs_on']]
            if lay['not_in_a_zone']:
                q = lay['not_in_a_zone']; zones[3].append([lay['strip']['label'], *[round(c, 3) for c in (*plate(q[0], q[1]), *plate(q[2], q[3]))]])
            one_env = (environment or 'all').lower() != 'all'   # one environment shown: its block and lines say nothing the view does not (the owner, 2026-11-14)
            skip = {sh['id'] for sh in lay['shapes'] if one_env and sh['type'] == 'A4.DeploymentEnvironment'}
            # a network is shown by its zone, not as a shape (the owner, 2026-11-14 — the 3D view only; the data keeps both records):
            # its address range goes in its zone's heading
            nets = [sh for sh in lay['shapes'] if sh['type'] == 'A4.CommunicationNetwork']
            skip |= {sh['id'] for sh in nets}
            at4 = {r['id']: (r.get('attributes') or {}) for r in recs}
            ranges = {}
            for sh in nets:
                rng = at4.get(sh['id'], {}).get('address_range')
                if sh['zone'] and rng: ranges.setdefault(sh['zone'], []).extend(rng if isinstance(rng, list) else [rng])
            for z in zones[3]:
                if len(z) > 5 and z[5] in ranges and not lay.get('headings'): z[0] = z[0] + ' · ' + ', '.join(ranges[z[5]])   # SDEM 0.19 puts them there itself
            dropped |= skip
            for sh in lay['shapes']:
                if sh['id'] in skip: continue
                k = SHAPE.get(sh['type'], 'obj')
                if sh['type'] == 'A4.SystemSoftware' and DATABASE.search(sh['name']): k = 'db'
                x, z = plate(*sh['at'])
                idx[sh['id']] = len(nodes); rtype[sh['id']] = sh['type']
                nodes.append([sh['id'], sh['name'], l, round(x, 3), round(z, 3), k, readable(sh['type'])] + ([sh['zone']] if sh['zone'] else []))
            inner += [(x['source'], x['target'], 2, x['kind'], 1 if x['shown_by'] == 'position' else 0) for x in lay['links'] if x['source'] not in skip and x['target'] not in skip]
            # a path is the line between the two nodes it connects (ArchiMate; SDEM PL-01 — the owner, 2026-11-16), labelled with its name and protocol
            inner += [(q['from'], q['to'], 2, f"path · {q['name']}" + (f" · {q['protocol']}" if q.get('protocol') else ''), 0) for q in lay.get('paths', [])]
            dropped |= {q['id'] for q in lay.get('paths', [])}
            zone_links = [[c['from'], c['to']] for c in lay['connections']]   # arrows between the regions (ZC-01, ZC-02); nesting is one region inside another
            continue
        for zl, types, x0, z0, x1, z1 in ZONES[l]:
            zr = [r for t in types for r in recs if r['type'] == t]
            if not zr:
                continue
            w, h = x1 - x0, z1 - z0
            cols = max(1, min(len(zr), round(math.sqrt(len(zr) * w / h))))
            rows = math.ceil(len(zr) / cols)
            for i, r in enumerate(zr):
                c, rw = i % cols, i // cols
                in_row = min(cols, len(zr) - rw * cols)
                x = x0 + w * (c + 0.5 + (cols - in_row) / 2) / cols
                z = z0 + h * (rw + 0.5) / rows + 0.12
                k = SHAPE.get(r['type'], 'obj')
                if r['type'] == 'A4.SystemSoftware' and DATABASE.search(r.get('name', '')):
                    k = 'db'
                idx[r['id']] = len(nodes)
                rtype[r['id']] = r['type']
                nodes.append([r['id'], r['name'], l, round(x, 3), round(z, 3), k, readable(r['type'])])
        missing = [r['id'] for r in recs if r['id'] not in idx]
        if missing:
            raise PublishError(f'{f}: records of a type the 3D view cannot place: {", ".join(missing)}')
        inner += [(rel['source'], rel['target'], 2, rel['kind'], 0) for rel in d.get('relationships', [])]

    with open(os.path.join(ws, 'mappings.json'), encoding='utf-8') as fh:
        maps = json.load(fh).get('mappings', [])
    # desnre 0.7.4: the draft is drawn. What SDEM proposed between layers (sdem link, sdem aid) and nobody has decided is sent as a
    # proposed link — the site draws it dashed. Whatever the registry already holds for the same link (approved, rejected …) stands.
    held = {(m['source']['id'], m['relationship'], m['target']['id']) for m in maps}
    import glob
    for pf in sorted(glob.glob(os.path.join(ws, 'aid', '*-proposals.json'))) + [os.path.join(ws, 'links', 'proposals.json')]:
        if not os.path.exists(pf): continue
        with open(pf, encoding='utf-8') as fh:
            for m in json.load(fh).get('mappings', []):
                k = (m['source']['id'], m['relationship'], m['target']['id'])
                if k not in held: held.add(k); maps.append({**m, 'status': 'proposed'})
    cross = []
    for m in maps:
        if m.get('status') not in SHOWN:
            continue
        a, b = m['source']['id'], m['target']['id']
        if a in dropped or b in dropped: continue   # a connection to another environment's record
        if a in idx and b in idx and nodes[idx[a]][2] > nodes[idx[b]][2]:
            a, b = b, a   # drawn from the upper layer down
        cross.append((a, b, 1 if m['status'] == 'approved' else 0, m['relationship'], 0))

    edges = []
    exists = set()
    for f in FILES:
        with open(os.path.join(ws, f), encoding='utf-8') as fh:
            exists |= {i['id'] for i in json.load(fh).get('instances', [])}
    for f in sorted(Path(ws).glob('*.json')):   # desnre 0.9: a metamodel extension's records (security.json) — in the workspace, shown in its own
        if f.name in FILES: continue          # viewpoint and tab, not on the Architecture plates: its links are not drawn either
        try: d = json.loads(f.read_text(encoding='utf-8'))
        except ValueError: continue
        if isinstance(d, dict) and isinstance(d.get('instances'), list): exists |= {i['id'] for i in d['instances'] if isinstance(i, dict) and 'id' in i}
    for a, b, ok, rel, imp in inner + cross:
        if a not in idx or b not in idx:
            if a in exists and b in exists: continue   # SDEM 0.19: a field or a location is in the workspace but not drawn — its links are not either
            raise PublishError(f'link {a} → {b} ({rel}) names a record not in the workspace')
        edges.append([idx[a], idx[b], ok, rel] + ([imp] if imp else []))

    # inside each zone, swap records between grid slots while that shortens their lines
    # (links inside the layer count fully; mappings count half — they pull blocks under each other)
    zone_of = {}
    for i, n in enumerate(nodes):
        if topology and n[2] == 3: continue                      # A4 by topology: placed, not shuffled
        if n[2] in laid_out:                                       # a layer SDEM laid out by what owns what: records swap only inside their own region,
            if len(n) > 7 and n[7] != 'R:' + n[0]: zone_of[i] = (n[2], n[7])   # and a region's own record (its anchor on the heading) never moves
            continue
        zone_of[i] = (n[2], next(zi for zi, z in enumerate(ZONES[n[2]]) if rtype[n[0]] in z[1]))
    touching = {i: [e for e in edges if i in (e[0], e[1])] for i in range(len(nodes))}

    def cost(i):
        return sum((1.0 if e[2] == 2 else 0.5) * math.hypot(nodes[e[0]][3] - nodes[e[1]][3], nodes[e[0]][4] - nodes[e[1]][4]) for e in touching[i])

    def swap(i, j):
        nodes[i][3], nodes[j][3] = nodes[j][3], nodes[i][3]
        nodes[i][4], nodes[j][4] = nodes[j][4], nodes[i][4]

    for _ in range(50):
        improved = False
        for i in range(len(nodes)):
            for j in range(i + 1, len(nodes)):
                if i not in zone_of or zone_of.get(i) != zone_of.get(j):
                    continue
                before = cost(i) + cost(j)
                swap(i, j)
                if cost(i) + cost(j) < before - 1e-6:
                    improved = True
                else:
                    swap(i, j)
        if not improved:
            break

    return {
        'source': {'workspace': os.path.basename(os.path.abspath(ws)), 'generator': GENERATOR},
        'counts': {'records': len(nodes), 'inner': len(inner), 'mappings': len(cross), 'proposed': sum(1 for c in cross if c[2] == 0)},
        'environment': environment,
        'zone_links': zone_links + [x for ls in zone_links_by_layer.values() for x in ls],
        'scale': round(scale * min(fits + [1]), 3),
        'zones': zones,
        'nodes': nodes,
        'edges': edges,
    }




GRAPH_LOOK = {'S': ('Security Architecture', 'controls, threats and trust boundaries — the Security extension\'s graph', '#ef5350')}


def integrity_graph(ws):
    """MID-02: every record and every link inside and between the graphs (`sdem model integrity --graph`) — the Knowledge Graph tab's tables
    are drawn from it, never from the files. None with an SDEM that cannot (before 0.21.7)."""
    r = run_sdem(ws, ['model', 'integrity', '--workspace', str(ws), '--graph', '--json'])
    try:
        g = json.loads(r.stdout) if r.returncode == 0 else None
    except ValueError:
        return None
    if not (isinstance(g, dict) and g.get('format') == 'sdem-integrity-graph/1'): return None
    if isinstance(g.get('store'), dict): g['store'] = {k: v for k, v in g['store'].items() if k != 'at'}   # DP-04: the same workspace, the same file — the build's number and fingerprints, not its clock time
    return no_local_paths(g, ws)


def build_integrity(ws, scale, what='--graph'):
    """MID-01, MID-02: the Metamodel viewpoint drawn from SDEM's own knowledge graphs alone (`sdem model integrity --graph`) — every record of
    every graph, the extensions' too, placed by SDEM; every link inside a graph and every link between graphs, each an ArchiMate relationship.
    None with an SDEM that cannot (before 0.21.7) — then the layout-based model is drawn as before."""
    r = run_sdem(ws, ['model', 'integrity', '--workspace', str(ws), what, '--json'])
    try:
        g = json.loads(r.stdout) if r.returncode == 0 else None
    except ValueError:
        g = None
    if not (isinstance(g, dict) and g.get('format') in ('sdem-integrity-graph/1', 'sdem-integrity-metamodel/1')): return None
    from sdem import api
    stack = {x['code']: x for x in (getattr(api, 'layers_in_use', lambda w: None)(ws) or [])}
    SH = {k.split('.')[-1]: v for k, v in SHAPE.items()}
    SH.update({'SecurityControl': 'doc', 'Threat': 'evt', 'TrustBoundary': 'node', 'DataDomain': 'obj', 'NetworkZone': 'node'})
    codes = [x['code'] for x in g['graphs']]
    def rect(q): return [round(c, 3) for c in (*plate(q[0], q[1]), *plate(q[2], q[3]))]
    nodes, idx = [], {}
    for x in g['records']:
        l = codes.index(x['graph']); fx, fz = plate(*x['at']); idx[x['id']] = len(nodes)
        nodes.append([x['id'], x['name'], l, round(fx, 3), round(fz, 3), SH.get(x['kind'], 'obj'), readable(x.get('type')), x['graph'] + ':' + x['group']])
    zones = [[[z['label'], *rect(z['rect']), x['code'] + ':' + z['label'].split(' · ')[0], None] for z in (g['zones'].get(x['code']) or [])] for x in g['graphs']]
    edges, own = [], {}
    for k in g['links']:
        a, b = idx.get(k['source']), idx.get(k['target'])
        if a is None or b is None: continue
        if a == b: own.setdefault(a, []).append(k.get('relationship') or k.get('kind')); continue   # a kind linking to its own kind: said on the shape, not drawn as a line
        if k['scope'] == 'between' and nodes[a][2] > nodes[b][2]: a, b = b, a   # drawn from the upper graph down
        edges.append([a, b, 0 if k['status'] == 'proposed' else (1 if k['scope'] == 'between' else 2), k.get('relationship') or k.get('kind')])
    if g['format'] == 'sdem-integrity-metamodel/1':   # a kind's label says where it comes from and how many records the design has of it
        for x in g['records']:
            n = nodes[idx[x['id']]]; n[6] = f"{x.get('archimate') or 'kind'} · {'core' if x['source'] == 'core' else 'extension ' + x['source']} · {x['records_in_design']} in the design" + (f" · links to its own kind by {', '.join(sorted(set(own[idx[x['id']]])))}" if idx[x['id']] in own else '')
    def look(x):
        L = stack.get(x['code']) or {}
        return GRAPH_LOOK.get(x['code']) or PLATE_LOOK.get(L.get('id'), (x['name'], '', '#9aa0a6'))
    tech = next((i for i, x in enumerate(g['graphs']) if (stack.get(x['code']) or {}).get('id') == 'technology'), len(codes) - 1)
    c = g['counts']
    return {'source': {'workspace': os.path.basename(os.path.abspath(ws)), 'generator': GENERATOR, 'from': 'sdem model integrity ' + what},
            'counts': {'records': c['records'], 'inner': c['inside'], 'mappings': c['between'] + c['proposed'], 'proposed': c['proposed']},
            'environment': 'all', 'zone_links': [], 'scale': scale, 'zones': zones, 'nodes': nodes, 'edges': edges,
            'layers': [{'code': x['code'], 'name': look(x)[0], 'sub': look(x)[1], 'color': look(x)[2]} for x in g['graphs']], 'zoneLayer': tech}


def build_020(ws, scale, environment='production'):
    """MIP-04 (MID-06): a design in SDEM 0.20's form drawn from its own layers — one plate per layer of its stack (Business, BIAN where it is
    on, Data, Application, Technology), each laid out by SDEM itself (`sdem layout --layer <code>`; Technology by its network zones), types
    matched by their own name whatever the numbering, the links between layers from its registry. No 0.19-shaped copy."""
    from sdem import api
    stack = getattr(api, 'layers_in_use', lambda w: None)(ws) or []
    if not stack: raise PublishError(f'{ws}: SDEM names no layers for this design (sdem.api.layers_in_use)')
    short = lambda t: str(t or '').split('.')[-1]
    SH = {k.split('.')[-1]: v for k, v in SHAPE.items()}
    nodes, idx, inner, dropped, zone_links, fits, zones = [], {}, [], set(), [], [], [[] for _ in stack]
    exists = set()
    def rect(r): return [round(c, 3) for c in (*plate(r[0], r[1]), *plate(r[2], r[3]))]
    def place(l, sh, skip=()):
        if sh['id'] in skip: return
        k = SH.get(short(sh['type']), 'obj')
        if short(sh['type']) == 'SystemSoftware' and DATABASE.search(sh.get('name') or ''): k = 'db'
        x, z = plate(*sh['at'])
        idx[sh['id']] = len(nodes)
        nodes.append([sh['id'], sh['name'], l, round(x, 3), round(z, 3), k, readable(sh['type'])] + ([sh['zone']] if sh.get('zone') else []))
    for l, L in enumerate(stack):
        f = Path(ws) / f"{L['id']}.json"
        doc = json.loads(f.read_text(encoding='utf-8')) if f.exists() else {'instances': [], 'relationships': []}
        exists |= {i['id'] for i in doc.get('instances', [])}
        if L['id'] == 'technology':
            lay = sdem_layout(ws, environment)
            dropped |= set(lay['left_out'])
            zones[l] = [[z['label'], *rect(z['rect']), z['id'], z['part_of']] for z in lay['zones']]
            zones[l] += [[f"runs on {g['platform']}", *rect(g['rect'])] for g in lay['runs_on']]
            if lay['not_in_a_zone']: zones[l].append([lay['strip']['label'], *rect(lay['not_in_a_zone'])])
            one_env = (environment or 'all').lower() != 'all'
            skip = {sh['id'] for sh in lay['shapes'] if (one_env and short(sh['type']) == 'DeploymentEnvironment') or short(sh['type']) == 'CommunicationNetwork'}
            dropped |= skip
            for sh in lay['shapes']: place(l, sh, skip)
            inner += [(x['source'], x['target'], 2, x['kind'], 1 if x['shown_by'] == 'position' else 0) for x in lay['links'] if x['source'] not in skip and x['target'] not in skip]
            inner += [(q['from'], q['to'], 2, f"path · {q['name']}" + (f" · {q['protocol']}" if q.get('protocol') else ''), 0) for q in lay.get('paths', [])]
            dropped |= {q['id'] for q in lay.get('paths', [])}
            zone_links += [[c['from'], c['to']] for c in lay['connections']]
            continue
        cl = sdem_containment(ws, L['code'])
        if not cl: raise PublishError(f"sdem layout --layer {L['code']} gave no layout for {L['name']} — the 3D view needs SDEM's layout for every layer")
        zones[l] = [[z['label'], *rect(z['rect']), z['id'], z['part_of']] for z in cl['zones']]
        if cl.get('strip'): zones[l].append([cl['strip']['label'], *rect(cl['strip']['rect'])])
        for sh in cl['shapes']: place(l, sh)
        inner += [(x['source'], x['target'], 2, x['kind'], 2 if x['shown_by'] == 'position' else 0) for x in cl['links']]
        zone_links += [[c['from'], c['to']] for c in cl['connections']]
        fits.append(cl.get('fit', 1) or 1)
    for f in sorted(Path(ws).glob('*.json')):   # an extension's records (security.json): in the workspace, shown in their own viewpoint
        try: d = json.loads(f.read_text(encoding='utf-8'))
        except ValueError: continue
        if isinstance(d, dict) and isinstance(d.get('instances'), list): exists |= {i['id'] for i in d['instances'] if isinstance(i, dict) and 'id' in i}
    mf = Path(ws) / 'mappings.json'
    maps = json.loads(mf.read_text(encoding='utf-8')).get('mappings', []) if mf.exists() else []
    held = {(m['source']['id'], m['relationship'], m['target']['id']) for m in maps}
    import glob
    for pf in sorted(glob.glob(os.path.join(ws, 'aid', '*-proposals.json'))) + [os.path.join(ws, 'links', 'proposals.json')]:
        if not os.path.exists(pf): continue
        with open(pf, encoding='utf-8') as fh:
            for m in json.load(fh).get('mappings', []):
                k = (m['source']['id'], m['relationship'], m['target']['id'])
                if k not in held: held.add(k); maps.append({**m, 'status': 'proposed'})
    cross = []
    for m in maps:
        if m.get('status') not in SHOWN: continue
        a, b = m['source']['id'], m['target']['id']
        if a in dropped or b in dropped: continue
        if a in idx and b in idx and nodes[idx[a]][2] > nodes[idx[b]][2]: a, b = b, a   # drawn from the upper layer down
        cross.append((a, b, 1 if m['status'] == 'approved' else 0, m['relationship'], 0))
    edges = []
    for a, b, ok, rel, imp in inner + cross:
        if a not in idx or b not in idx:
            if a in exists and b in exists: continue   # a field, a location, an extension's record: in the workspace, not drawn here
            raise PublishError(f'link {a} → {b} ({rel}) names a record not in the workspace')
        edges.append([idx[a], idx[b], ok, rel] + ([imp] if imp else []))
    tech = next(i for i, L in enumerate(stack) if L['id'] == 'technology')
    return {
        'source': {'workspace': os.path.basename(os.path.abspath(ws)), 'generator': GENERATOR},
        'counts': {'records': len(nodes), 'inner': len(inner), 'mappings': len(cross), 'proposed': sum(1 for c in cross if c[2] == 0)},
        'environment': environment, 'zone_links': zone_links, 'scale': round(scale * min(fits + [1]), 3),
        'zones': zones, 'nodes': nodes, 'edges': edges,
        'layers': [{'code': L['code'], 'name': PLATE_LOOK.get(L['id'], (L['name'],))[0], 'sub': PLATE_LOOK.get(L['id'], ('', ''))[1],
                    'color': PLATE_LOOK.get(L['id'], ('', '', '#9aa0a6'))[2]} for L in stack],
        'zoneLayer': tech,
    }


LAYERS = ('A1', 'A2', 'A3', 'A4')
WS_FILES = FILES + ['mappings.json', 'requirements.json', 'sdem-profile.json']


def carry_packs(files, profile_files):
    """MX-01: a metamodel extension the workspace includes (\"ext:<name>\") is not installed on the site — so its pack, and the
    standards the pack includes, go with the design as files (ext/<name>/…), and the published profile names that copy."""
    prof = files.get('sdem-profile.json')
    if not prof: return
    incs = []
    for inc in prof.get('includes', []):
        if not str(inc).startswith('ext:'): incs.append(inc); continue
        name = inc[4:]
        prog = shutil.which(f'sdem-{name}', path=str(Path(sys.executable).parent)) or shutil.which(f'sdem-{name}')
        try: man = json.loads(subprocess.run([prog, '--manifest'], capture_output=True, text=True, timeout=20).stdout) if prog else {}
        except (OSError, ValueError, subprocess.SubprocessError): man = {}
        pack = Path(man.get('pack') or '')
        if not pack.is_file(): incs.append(inc); continue   # SDEM refuses it on the site too (MX-11a): said, not hidden
        doc = json.loads(pack.read_text(encoding='utf-8')); base = f'ext/{name}'
        profile_files[f'{base}/{pack.name}'] = doc
        for sub in doc.get('includes', []):
            f = (pack.parent / sub)
            if f.is_file(): profile_files[f'{base}/{sub}'] = json.loads(f.read_text(encoding='utf-8'))
        incs.append(f'{base}/{pack.name}')
    files['sdem-profile.json'] = {**prof, 'includes': incs}


DOCUMENT = 'document'   # the one report written as Markdown (shown under the layer's Document Output); every other is JSON
GUIDE_MAX = 2000         # XA-02: an agent guide's length; a longer one is cut, with a note (XA-06)
_MANIFESTS = {}


def manifest(ws, name):
    """An installed extension's manifest (`sdem-<name> --manifest`), read once; {} when it is not installed or does not answer."""
    if name not in _MANIFESTS:
        try:
            m = run_sdem(ws, [name, '--manifest']); _MANIFESTS[name] = (json.loads(m.stdout) if m.returncode == 0 else {}) or {}
        except (subprocess.TimeoutExpired, OSError, ValueError): _MANIFESTS[name] = {}
    return _MANIFESTS[name]


def reports(man):
    """XA-01: the read-only reports an extension declares — its manifest's viewer `results` (or a top-level `results`). Only names: a
    name that could be read as an option or a path is ignored."""
    rs = ((man.get('viewer') or {}).get('results') or man.get('results') or [])
    return [x for x in rs if isinstance(x, str) and re.fullmatch(r'[a-z][a-z0-9-]{0,39}', x)]


def agent_guide(man):
    """XA-02, XA-06: the extension's short description of its subject for the AI agent — plain text, at most GUIDE_MAX characters."""
    g = man.get('agent_guide')
    if not isinstance(g, str) or not g.strip(): return None
    g = g.strip()
    return g if len(g) <= GUIDE_MAX else g[:GUIDE_MAX].rstrip() + ' … (cut: a guide is at most 2,000 characters, XA-06)'


def extension_results(ws, files):
    """XA-03: the results of each included extension's read-only reports, as its own manifest declares them (e.g. `sdem security review
    --json`), run here where the extension is installed, so the site's agent can quote them without the extension. No extension is named
    here. An extension not installed, or a command that fails or hangs, is left out — the design still publishes (AUD-30). The
    workspace's local path is never sent."""
    out = {}
    incl = [i[4:] for i in ((files.get('sdem-profile.json') or {}).get('includes') or []) if isinstance(i, str) and i.startswith('ext:')]
    for name in incl:
        cmds = reports(manifest(ws, name))
        for cmd in (c for c in cmds if c != DOCUMENT):
            try: r = run_sdem(ws, [name, cmd, '--workspace', str(ws), '--json'])
            except (subprocess.TimeoutExpired, OSError): continue   # AUD-30: a command that hangs or cannot start is left out — the design still publishes
            try: d = json.loads(r.stdout) if r.returncode == 0 else None
            except ValueError: d = None
            if isinstance(d, dict):
                d.pop('workspace', None)
                out.setdefault(name, {})[cmd] = d
        if DOCUMENT in cmds:
            try: r = run_sdem(ws, [name, DOCUMENT, '--workspace', str(ws)])
            except (subprocess.TimeoutExpired, OSError): r = None
            if r is not None and r.returncode == 0 and r.stdout.strip(): out.setdefault(name, {})['document'] = no_local_paths(r.stdout, ws)
    return out


def _decisions(ws, kind):
    """SDEM's recorded decisions of one kind (GV-01), oldest first."""
    out = []
    for f in sorted((Path(ws) / 'decisions').glob('GD-*.json')) if (Path(ws) / 'decisions').is_dir() else []:
        try: d = json.loads(f.read_text(encoding='utf-8'))
        except (OSError, ValueError): continue
        if d.get('kind') == kind: out.append(d)
    return sorted(out, key=lambda d: d.get('at') or '')


def extension_states(ws, files, results):
    """EL-07, EL-09, EL-16: each metamodel extension this design has used, with its state read from SDEM's own records — never inferred
    from a missing file: `on` (included now: since when and by whom, its version, its results stamped with when they were computed),
    or `off` (switched off: when, by whom, why, the decision and the archive). One never switched on is absent. Purges travel too, so
    the site can remove what a person purged from its previous version and document history."""
    incl = {i[4:] for i in ((files.get('sdem-profile.json') or {}).get('includes') or []) if isinstance(i, str) and i.startswith('ext:')}
    on_d = {d.get('subject', '')[4:]: d for d in _decisions(ws, 'include_in_profile') + _decisions(ws, 'restore_from_archive') if str(d.get('subject', '')).startswith('ext:')}
    off_d = {d.get('subject', '')[4:]: d for d in _decisions(ws, 'exclude_from_profile') if str(d.get('subject', '')).startswith('ext:')}
    out, now = {}, datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0).isoformat()
    for name in sorted(incl | set(off_d)):
        if name in incl:
            d, man = on_d.get(name) or {}, manifest(ws, name)
            out[name] = {'state': 'on', 'version': man.get('version'), 'since': (d.get('at') or '')[:10] or None, 'by': d.get('named_person'), 'decision': d.get('id'),
                         'results': results.get(name) or {}, 'results_at': now if results.get(name) else None,
                         **({'description': man['description']} if isinstance(man.get('description'), str) else {}),   # XA-05: what the agent lists
                         **({'scope': {k: v for k, v in man['scope'].items() if k in ('across', 'within')}} if isinstance(man.get('scope'), dict) else {}),   # MX-18: a layer of its own, or types within one
                         'reports': reports(man), 'agent_guide': agent_guide(man),
                         **({'overlay': man['viewer']['overlay']} if isinstance((man.get('viewer') or {}).get('overlay'), dict) else {})}   # MID-09: how a viewer draws it
        else:
            d = off_d[name]; det = d.get('details') or {}
            out[name] = {'state': 'off', 'since': (d.get('at') or '')[:10] or None, 'by': d.get('named_person'), 'reason': det.get('reason'),
                         'decision': d.get('id'), 'archive': det.get('archive')}
    purges = [{'extension': (d.get('subject') or '').replace('ext:', ''), 'decision': d.get('id'), 'at': (d.get('at') or '')[:10]} for d in _decisions(ws, 'purge_extension_data')]
    return out, purges


def extension_changes(live, new):
    """EL-08: what a publish changes about extensions, against the live design — '+' switched on, '−' switched off, '~' results refreshed."""
    def state(b, n):
        e = ((b or {}).get('extensions') or {}).get(n)
        if not isinstance(e, dict): return None
        if 'state' in e: return e
        return {'state': 'on', 'results': e} if e else None   # a design published before 0.8.0: results only, so on
    lines = []
    for n in sorted(set(((live or {}).get('extensions') or {})) | set((new or {}).get('extensions') or {})):
        a, b = state(live, n), state(new, n)
        if (a or {}).get('state') != 'on' and (b or {}).get('state') == 'on':
            lines.append(f"+ {n} ({b.get('version') or 'version not known'}) — switched on" + (f" {b['since']} by {b['by']}" if b.get('since') and b.get('by') else ''))
        elif (a or {}).get('state') == 'on' and (b or {}).get('state') != 'on':
            lines.append(f"− {n} — switched off" + (f" {b['since']} by {b['by']}" if b and b.get('since') else '') + (f': "{b["reason"]}"' if b and b.get('reason') else '') + ' — the site will say so')
        elif (b or {}).get('state') == 'on' and json.dumps((a or {}).get('results'), sort_keys=True) != json.dumps(b.get('results'), sort_keys=True):
            lines.append(f"~ {n} — its results refreshed")
    return lines


LOCAL = re.compile(r"""(?:[A-Za-z]:[\\/]|/)[^\s"'`<>|,;)]*""")   # an absolute path, Unix or Windows, up to a space or a quote


def profile_parts(ws, paths):
    """0.11.12 (AUD-31): the files a design's profile builds on, keyed as the site will place them beside the design. A file the
    profile names by its own path (an organisation's standard, ../standards/org.json) keeps that path relative to the workspace, as the
    profile wrote it, so it resolves the same in the browser. A file included by name (sdem:…, ext:…) is SDEM's or an extension's own
    and resolves from the install, never from its place on this computer: it is keyed by its file name alone, under shipped/ — so no
    folder on the architect's computer (../Documents/…, a virtual environment) is published."""
    root = Path(ws).resolve()
    texts = {p.resolve(): p.read_text(encoding='utf-8', errors='replace') for p in [root / 'sdem-profile.json', *paths] if p.is_file()}
    def named(q):   # another profile file names q by its path: a whole JSON string, relative to that file or absolute
        return any(f'"{r}"' in t for p, t in texts.items() if p != q for r in (Path(os.path.relpath(q, p.parent)).as_posix(), str(q)))
    out = {}
    for f in paths:
        q = f.resolve(); rel = Path(os.path.relpath(q, root)).as_posix()
        by_path = not rel.startswith('../') or (rel.count('../') <= 4 and named(q))
        key = rel if by_path else f'shipped/{q.name}'
        n = 2
        while key in out and not by_path: key = f'shipped/{q.stem}-{n}{q.suffix}'; n += 1
        out[key] = json.loads(q.read_text(encoding='utf-8'))
    return out


def no_local_paths(x, ws):
    """0.7.8, 0.7.10 (AUD-25): what is published names no folder on the architect's computer. A path inside the workspace becomes
    relative to it; a file elsewhere becomes its file name; a folder elsewhere becomes '…' — never a name such as the user's. Also
    inside longer text (a message naming a file). Only paths in the workspace, the home folder or the temporary folders are changed —
    an API path such as /payments, a duration like ~200ms, or /tmp and /etc in a sentence are left as they are."""
    import tempfile
    root, home = Path(ws).resolve(), Path.home().resolve()
    private = [home, Path(tempfile.gettempdir()).resolve()]   # where a person's own folders are: their home, the temporary folders
    def one(t):
        try:
            p = Path(t)
            if not p.is_absolute(): return t
            q = p.resolve()
            if q == root or root in q.parents: return q.relative_to(root).as_posix() or '.'
            if not (q == home or any(d in q.parents for d in private)): return t   # inside home or a temp folder is personal; /tmp itself, /etc, /payments are not
            return q.name if q.suffix else '…'
        except (OSError, ValueError, RuntimeError): return t
    def fix(t):
        if not isinstance(t, str) or len(t) < 2 or len(t) > 20000: return t
        if '/' not in t and '\\' not in t: return t
        return LOCAL.sub(lambda m: one(m.group(0)), t)
    if isinstance(x, dict): return {k: no_local_paths(v, ws) for k, v in x.items()}
    if isinstance(x, list): return [no_local_paths(v, ws) for v in x]
    return fix(x)


def viewpoints(js):
    """ARV-23 (0.8.1): SDEM's viewpoint definitions — what each plate draws and leaves out, as data — for the site to draw from. An SDEM
    without `sdem viewpoint` gives none, and the site draws as before (ARV-24)."""
    out = {}
    for v in ((js(['viewpoint', 'list', '--json']) or {}).get('viewpoints') or []):
        d = js(['viewpoint', 'show', v['name'], '--json'])
        if isinstance(d, dict): d.pop('sdem', None); out[v['name']] = d
    return out


def workspace_bundle(ws, v, mm, origin=None):
    """DW-40: what the workbench shows — the workspace's own files, and what SDEM says about them: the check report, each layer's
    document, the kinds of record each layer allows (with the profile's), and how each layer is drawn. All through SDEM's commands."""
    def js(args):
        r = run_sdem(ws, args)
        try: return json.loads(r.stdout)
        except ValueError: return None
    own020 = is_020(ws)   # MIP-04 (MID-06): a design in 0.20's form is bundled as it is — its own files, numbered as SDEM numbers it
    if own020:
        from sdem import api
        stack = getattr(api, 'layers_in_use', lambda w: None)(ws) or []
        codes, ws_files = tuple(x['code'] for x in stack), [f"{x['id']}.json" for x in stack] + ['mappings.json', 'requirements.json', 'sdem-profile.json']
    else: codes, ws_files = LAYERS, WS_FILES
    files = {}
    for f in ws_files:
        p = Path(ws) / f
        if p.exists():
            files[f] = json.loads(p.read_text(encoding='utf-8'))
    docs = {}
    for L in codes:
        r = run_sdem(ws, ['document', '--workspace', str(ws), '--layer', L])
        if r.returncode == 0: docs[L] = r.stdout
    profile, profile_files = None, {}
    if 'sdem-profile.json' in files:   # DW-32: the profile as SDEM merges it, and the files it builds on (its bases, standards, patterns)
        profile = js(['profile', 'show', '--workspace', str(ws), '--json'])
        parts = [Path(p.get('file', '')) for p in ((profile or {}).get('chain') or [])[:-1] + ((profile or {}).get('included') or [])]
        profile_files.update(profile_parts(ws, [f for f in parts if f.is_file()]))
    for l in ((profile or {}).get('layers') or []):   # a profile's own layers — e.g. the security architecture's security.json (MX, LR-11)
        p = Path(ws) / l.get('file', '')
        if l.get('file') and p.is_file() and l['file'] not in files: files[l['file']] = json.loads(p.read_text(encoding='utf-8'))
    added = [l['code'] for l in ((profile or {}).get('layers') or []) if l.get('code') and l['code'] not in codes]
    for L in added:   # 0.7.7: an added layer's document and kinds of record too — the workbench's Document Output and Metamodel for e.g. Security
        r = run_sdem(ws, ['document', '--workspace', str(ws), '--layer', L])
        if r.returncode == 0: docs[L] = r.stdout
    o = origin or ws   # XA-10: an extension reports on the design itself — never on the 0.19 copy the plates are built from, whose numbers are not the design's
    own_docs = {}   # DW-77: in a design in the 0.20 form, each of its layers' documents as the design numbers them (Data apart from Application), keyed by layer id
    if origin and is_020(origin):
        from sdem import api
        for x in (getattr(api, 'layers_in_use', lambda w: None)(origin) or []):
            r = run_sdem(origin, ['document', '--workspace', str(origin), '--layer', x['code']])
            if r.returncode == 0: own_docs[x['id']] = r.stdout
    ext, purges = extension_states(o, files, no_local_paths(extension_results(o, files), o))   # EL-07: {name: {state, …, results}}
    carry_packs(files, profile_files)
    return {
        'extensions': ext, 'extension_purges': purges,
        'sdem': v, 'metamodel': mm, 'files': files, 'profile': no_local_paths(profile, ws), 'profile_files': profile_files,
        'check': no_local_paths(js(['check', '--workspace', str(ws), '--json']), ws),
        'documents': docs,
        **({'documents_by_layer': own_docs} if own_docs else {}),
        **({'chains': chains} if (chains := design_chains(o)) else {}),
        **({'gaps': gaps} if (gaps := design_gaps(o)) else {}),
        **({'integrity': ig} if (ig := design_integrity(o)) else {}),
        **({'metamodel_view': mv} if (mv := build_integrity(o, 0.5, '--metamodel')) else {}),
        **({'integrity_graph': ig2} if (ig2 := integrity_graph(o)) else {}),   # the Knowledge Graph tab's records and links, as SDEM gives them   # the Metamodel Core and Extensions drawn (SDEM 0.21.8)
        **({'design': own} if (own := own_form(o, profile)) else {}),
        'status': no_local_paths(health(js(['status', '--workspace', str(ws), '--json'])), ws),
        'types': {L: (js(['types', L, '--workspace', str(ws), '--json']) or {}).get('types', []) for L in codes + tuple(added)},
        'viewpoints': viewpoints(js),   # ARV-23: the viewpoint definitions SDEM defines (each type's ArchiMate notation is in 'types')
        'layouts': {L: js(['layout', '--layer', L, '--workspace', str(ws), '--json']) for L in codes},
    }


def own_form(ws, profile=None):
    """MIP-04 (SDEM's metamodel integrity plan; MID-06): the design in its own form — each layer as the design keeps it (its file, its
    records with their stable type ids, its links), numbered as SDEM numbers the design, with the kinds of record each layer allows (each
    with its stable id), and the links between layers. The site reads this; the 0.19-shaped copy beside it is for older pages only.
    None for a design in 0.19's form."""
    if not is_020(ws): return None
    from sdem import api
    stack = getattr(api, 'layers_in_use', lambda w: None)(ws) or []
    js = lambda args: (lambda r: json.loads(r.stdout) if r.returncode == 0 and r.stdout.strip().startswith('{') else None)(run_sdem(ws, args))
    layers = []
    def add(lid, code, name, file, position):
        f = Path(ws) / file
        if not f.exists(): return
        doc = json.loads(f.read_text(encoding='utf-8'))
        types = (js(['types', code, '--workspace', str(ws), '--json']) or {}).get('types', [])
        for t in types:   # ST-01: a type's stable id — its layer's id and its name (a profile's or extension's type keeps its own)
            short = str(t.get('type', '')).split('.')[-1]
            t['id'] = t['type'] if position != 'stack' else f'{lid}.{short}'
        layers.append({'id': lid, 'code': code, 'name': name, 'position': position, 'file': file,
                       'instances': doc.get('instances', []), 'relationships': doc.get('relationships', []), 'types': types})
    for x in stack: add(x['id'], x['code'], x.get('name') or x['code'], f"{x['id']}.json", 'stack')
    for L in ((profile or {}).get('layers') or []):
        if L.get('position') in ('above', 'below', 'across') and L.get('file'):
            add(L.get('id') or L['code'], L['code'], L.get('name') or L['code'], L['file'], L['position'])
    mf = Path(ws) / 'mappings.json'
    return {'form': '0.20', 'layers': layers, 'mappings': json.loads(mf.read_text(encoding='utf-8')).get('mappings', []) if mf.exists() else []}


_ANSWERS = {}
def design_chains(ws):
    """MIP-03 (SDEM's metamodel integrity plan; MID-02): every record's full trace, worked out by SDEM (`sdem trace ALL`) on the design
    itself, so the site lights what SDEM computed and never walks the graph on its own. None with an SDEM that cannot (before 0.21)."""
    return _answers(ws).get('chains')


def design_integrity(ws):
    """MID-01…MID-10: the design in the metamodel integrity reference shape (`sdem model integrity`) — core, extensions, federated and
    local graphs — for the Health, Metamodel and Knowledge Graph views to draw. None with an SDEM that cannot (before 0.21.4)."""
    r = run_sdem(ws, ['model', 'integrity', '--workspace', str(ws), '--json'])
    try:
        d = json.loads(r.stdout) if r.returncode == 0 else None
    except ValueError:
        return None
    if not (isinstance(d, dict) and d.get('format') == 'sdem-integrity/1'): return None
    v = run_sdem(ws, ['model', 'integrity', '--workspace', str(ws), '--check', '--json'])   # SDEM's verdict, rule by rule (SDEM 0.21.6) — met or not, never the site's
    try:
        vj = json.loads(v.stdout) if v.returncode in (0, 1) else None
    except ValueError:
        vj = None
    if isinstance(vj, dict) and vj.get('format') == 'sdem-integrity-check/1': d['check'] = vj
    return no_local_paths(d, ws)


def design_gaps(ws):
    """MIP-05, MID-02: every record accounted for, and each layer's figures (`sdem trace GAPS`), worked out by SDEM — the Health tab shows
    them. None with an SDEM that cannot (before 0.21.2)."""
    return _answers(ws).get('gaps')


def _answers(ws):
    """SDEM's answers that need the design's graph — built once for both."""
    key = (str(Path(ws).resolve()), max((f.stat().st_mtime_ns for f in Path(ws).glob('*.json')), default=0))   # the design as it is now
    if key in _ANSWERS: return _ANSWERS[key]
    out = {}
    with tempfile.TemporaryDirectory() as t:
        g = Path(t) / 'graph'
        if run_sdem(ws, ['build', '--workspace', str(ws), '-o', str(g)]).returncode == 0:
            for name, arg, fmt in (('chains', 'ALL', 'sdem-chains/1'), ('gaps', 'GAPS', 'sdem-gaps/1')):
                r = run_sdem(ws, ['trace', arg, '--graph', str(g), '--json'])
                try:
                    d = json.loads(r.stdout) if r.returncode == 0 else None
                except ValueError:
                    d = None
                if isinstance(d, dict) and d.get('format') == fmt: out[name] = d
    _ANSWERS.clear(); _ANSWERS[key] = out
    return out


def health(st):
    """What `sdem status` says of the design, for the workbench's Health tab: its state, how complete it is by SDEM's completeness
    standard, its patterns, and SDEM's verdicts — integrity, conformance, completeness, maturity, security, approval (SDEM 0.22.1). Never the workspace's folder, the next commands or the sources — those are the publisher's computer."""
    if not isinstance(st, dict): return None
    keep = ('state', 'layers', 'missing_layers', 'connections', 'counts', 'completeness', 'patterns', 'verdicts')   # 0.11.12: SDEM's six verdicts (CPL-21), each apart
    return {k: st[k] for k in keep if k in st}


def is_020(ws):
    """A workspace in SDEM 0.20's form: its layer files named by layer (business.json, data.json, application.json …)."""
    p = Path(ws)
    return not (p / 'a1-business.json').exists() and any((p / f'{l}.json').exists() for l in ('business', 'data', 'application'))


def is_workspace(ws):
    return Path(ws, 'a1-business.json').exists() or is_020(ws)


@contextlib.contextmanager
def as_019(ws):
    """DL-23 (SDEM's data-layer spec): a workspace in SDEM 0.20's form is published as 0.19 held it — the four plates the site draws,
    Data inside Application as its Architecture view shows it (A3-1 Data, A3-2 Application). SDEM writes that copy (sdem.api.export_019);
    the workspace itself is only read. A five-plate model is the site's to decide."""
    if not is_020(ws):
        yield ws; return
    try:
        from sdem import api
        export = api.export_019
    except (ImportError, AttributeError):
        raise PublishError(f'{ws} is in SDEM 0.20\'s form, and this SDEM cannot write it in 0.19\'s (sdem.api.export_019) — upgrade SDEM')
    tmp = Path(tempfile.mkdtemp()); out = tmp / Path(ws).resolve().name
    try:
        export(ws, out); yield out
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def model_for(ws, name, environment='production', scale=0.5, need_mark=True):
    """DP-01…DP-04: the gates, then the model with its header, validated. The same workspace always gives the same model (EXT-13)."""
    if not NAME.match(name or ''):
        raise PublishError(f'--name must be lower-case letters, digits and dashes, at most 40 (got {name!r})')
    stack = None
    if is_020(ws):   # SDEM 0.20: the design's own layers, as SDEM numbers them — the site labels its plates with them and gives BIAN its own view
        from sdem import api
        stack = getattr(api, 'layers_in_use', lambda w: None)(ws)
    if stack:   # MIP-04 (MID-06): drawn from the design's own layers — no 0.19-shaped copy for the 3D model
        v, mm = gates(ws, need_mark)
        body = build_integrity(ws, scale) or build_020(ws, scale, environment=environment)   # MID-01: from SDEM's knowledge graphs where SDEM gives them
        model = {'format': 'desnre-model', 'format_version': 1, 'name': name, 'data': 'synthetic', **body, 'source': {**body['source'], 'sdem': v, 'metamodel': mm}}
        errs = validate(model)
        if errs: raise PublishError('the model does not match its schema:\n  ' + '\n  '.join(errs[:10]))
        model['workspace'] = workspace_bundle(ws, v, mm, origin=ws)   # the design itself, in its own form — no 0.19-shaped copy
        model['workspace']['stack'] = stack
        return model
    with as_019(ws) as w:
        return _model_for(w, name, environment, scale, need_mark, origin=ws)


DATA_TYPES = ('A3.DataEntity', 'A3.DataAttribute', 'A3.DataDomain')   # SDEM DAR-01: a data domain is Data's too
PLATE_LOOK = {'business': ('Business Architecture', 'the business view', '#e3b667'), 'bian': ('Service Domains', 'the BIAN service domains', '#dba3e3'),
              'data': ('Data Architecture', 'the data objects and their fields', '#7fd3cf'), 'application': ('Application Architecture', 'the components and their flows', '#86b9f5'),
              'technology': ('Technology Architecture', 'where the software runs', '#84d39f')}


def _data_ids(ws):
    """The records of the Data layer in a workspace written in 0.19's form: data entities and attributes, and a profile's types that extend them."""
    d = json.loads((Path(ws) / 'a3-application.json').read_text(encoding='utf-8')) if (Path(ws) / 'a3-application.json').exists() else {}
    prof = json.loads((Path(ws) / 'sdem-profile.json').read_text(encoding='utf-8')) if (Path(ws) / 'sdem-profile.json').exists() else {}
    ext = {t.get('type') for t in prof.get('types', []) if any(e in DATA_TYPES for e in ([t.get('extends')] if isinstance(t.get('extends'), str) else t.get('extends') or []))}
    return {i['id'] for i in d.get('instances', []) if i.get('type') in DATA_TYPES or i.get('type') in ext}


def split_data_plate(model, data_ids, stack):
    """SDEM 0.20 on the Metamodel view: the model built as the site's four plates (business, BIAN, application with its data, technology)
    laid out as the design's own layers — Data's records on a plate of their own, and BIAN's plate only where the design has BIAN. A zone of
    the Application plate that holds only data moves with its records; a data record in a zone shared with application records stays
    without one on the Data plate. The model then names its plates (layers, zoneLayer: technology's network zones)."""
    nodes, zones = model['nodes'], model['zones']
    ids = [l['id'] for l in stack]; pos = {i: k for k, i in enumerate(ids)}
    keys = lambda z: {z[0], 'G:' + str(z[0])} | ({z[5], 'R:' + str(z[5])} if len(z) > 5 and z[5] else set())
    members = lambda z: [n for n in nodes if n[2] == 2 and len(n) > 7 and n[7] in keys(z)]
    to_data, to_app = [], []
    for z in zones[2]:
        m = members(z)
        (to_data if 'data' in pos and m and all(n[0] in data_ids for n in m) else to_app).append(z)
    moved = set().union(*[keys(z) for z in to_data]) if to_data else set()
    if 'bian' not in pos and any(n[2] == 1 for n in nodes):
        raise PublishError('the design has no BIAN layer, but records were drawn on its plate')
    for n in nodes:
        old = n[2]
        if old == 2:
            if n[0] in data_ids and 'data' in pos:
                n[2] = pos['data']
                if len(n) > 7 and n[7] and n[7] not in moved: n[7] = None   # its zone stays on the Application plate
            else: n[2] = pos['application']
        else: n[2] = pos[{0: 'business', 1: 'bian', 3: 'technology'}[old]]
    new = [[] for _ in ids]
    new[pos['business']] = zones[0]
    if 'bian' in pos: new[pos['bian']] = zones[1]
    if 'data' in pos: new[pos['data']] = to_data
    new[pos['application']] = to_app
    new[pos['technology']] = zones[3]
    model['zones'] = new
    model['layers'] = [{'code': l['code'], 'name': PLATE_LOOK.get(l['id'], (l['name'],))[0], 'sub': PLATE_LOOK.get(l['id'], ('', ''))[1], 'color': PLATE_LOOK.get(l['id'], ('', '', '#9aa0a6'))[2]} for l in stack]
    model['zoneLayer'] = pos['technology']
    return model


def _model_for(ws, name, environment, scale, need_mark, origin=None):
    v, mm = gates(ws, need_mark)
    body = build(ws, scale, environment=environment)
    model = {'format': 'desnre-model', 'format_version': 1, 'name': name, 'data': 'synthetic',
             **body, 'source': {**body['source'], 'sdem': v, 'metamodel': mm}}
    errs = validate(model)
    if errs:
        raise PublishError('the model does not match its schema:\n  ' + '\n  '.join(errs[:10]))
    model['workspace'] = workspace_bundle(ws, v, mm, origin)   # DW-40: kept beside the 3D model by the site, for the workbench
    return model


def dumps(model):
    return json.dumps(model, ensure_ascii=False, separators=(',', ':')) + '\n'


# ---------- the site's API (DP-05, DP-10…DP-13; accounts DA-30, DA-40) ----------

def token(key):
    """A token from the environment or, on a Mac, the login Keychain (security find-generic-password -s <key>) — never a file (EXT-12)."""
    if os.environ.get(key):
        return os.environ[key]
    if sys.platform == 'darwin' and shutil.which('security'):
        r = subprocess.run(['security', 'find-generic-password', '-s', key, '-w'], capture_output=True, text=True)
        if r.returncode == 0 and r.stdout.strip():
            return r.stdout.strip()
    return ''


def keep_token(value):
    """DA-40: the personal token goes in the Mac's Keychain; elsewhere the person sets DESNRE_TOKEN themselves. True if kept."""
    if sys.platform == 'darwin' and shutil.which('security'):
        user = os.environ.get('USER', 'desnre')
        return subprocess.run(['security', 'add-generic-password', '-U', '-a', user, '-s', 'DESNRE_TOKEN', '-w', value],
                              capture_output=True).returncode == 0
    return False


def forget_token():
    if sys.platform == 'darwin' and shutil.which('security'):
        return subprocess.run(['security', 'delete-generic-password', '-s', 'DESNRE_TOKEN'], capture_output=True).returncode == 0
    return False


def call(method, path, tok=None, body=None, site=None):
    url = (site or SITE).rstrip('/') + path
    headers = {'Content-Type': 'application/json', 'User-Agent': GENERATOR}
    if tok:
        headers['Authorization'] = 'Bearer ' + tok
    req = urllib.request.Request(url, data=body.encode('utf-8') if body is not None else None, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return json.loads(r.read().decode('utf-8') or '{}')
    except urllib.error.HTTPError as e:
        try: why = json.loads(e.read().decode('utf-8')).get('error', '')
        except ValueError: why = ''
        raise PublishError(f'{method} {url}: {e.code} {why or e.reason}')
    except urllib.error.URLError as e:
        raise PublishError(f'{method} {url}: {e.reason}')


def signed_in(site):
    """The person's token and who it belongs to — or a plain instruction to sign in (DA-40)."""
    tok = token('DESNRE_TOKEN')
    if not tok:
        raise PublishError(f"you are not signed in — create a token on {(site or SITE).rstrip('/')}/account, then: sdem desnre login")
    return tok, call('GET', '/api/me', tok, None, site)


class Target:
    """Where a model goes: the person's own page (/u/<username>/<name>, the default) or — for the site's owner — the hero page."""
    def __init__(self, a):
        self.site, self.hero = a.site, getattr(a, 'hero', False)
        if self.hero:   # the owner's personal token (an admin), else the two shared tokens while they last (DA-42)
            mine = token('DESNRE_TOKEN')
            self.send_tok, self.live_tok = (mine, mine) if mine else (token('DESNRE_PUBLISH_TOKEN'), token('DESNRE_APPROVE_TOKEN'))
            if not self.send_tok:
                raise PublishError('the hero page is the site owner\'s — sign in with an admin account (sdem desnre login)')
            self.user = ''
        else:
            tok, me = signed_in(a.site)
            self.send_tok = self.live_tok = tok
            self.user = me['username']

    def path(self, name):
        return f'/api/models/{name}' if self.hero else f'/api/u/{self.user}/{name}'


# ---------- the commands ----------

def slug(folder):
    n = re.sub(r'[^a-z0-9-]+', '-', Path(folder).resolve().name.lower()).strip('-')[:40].strip('-')
    return n or 'model'


def who():
    r = subprocess.run(['git', 'config', 'user.name'], capture_output=True, text=True) if shutil.which('git') else None
    return (r.stdout.strip() if r and r.returncode == 0 else '') or os.environ.get('USER', '')


def name_of(target):
    """A workspace folder (its recorded name, else its folder name) or a model name."""
    p = Path(target)
    if p.is_dir():
        try:
            return json.loads((p / MARK).read_text(encoding='utf-8')).get('name') or slug(p)
        except (OSError, ValueError):
            return slug(p)
    if not NAME.match(target):
        raise PublishError(f'{target!r} is neither a workspace folder nor a model name')
    return target


def confirm_made_up(ws, by, yes):
    """EXT-11: the mark is a person's statement. Asked once, recorded with who said it."""
    p = Path(ws) / MARK
    try:
        m = json.loads(p.read_text(encoding='utf-8'))
        if m.get('data') == 'synthetic' and m.get('marked_by'):
            return m
    except (OSError, ValueError):
        m = {}
    if not yes:
        if not sys.stdin.isatty():
            raise PublishError(f'{ws} is not yet confirmed as made-up data — run create in a terminal to answer, or add --yes to confirm it')
        print(f'The DESNRE site is public. Is {ws} made-up data only — no real organisation\'s architecture? [y/N] ', end='', flush=True)
        if input().strip().lower() not in ('y', 'yes'):
            raise PublishError('not confirmed — nothing was sent')
    by = (by or who()).strip()
    if not by:
        raise PublishError('who is confirming? add --by "<your name>"')
    m = {**m, 'data': 'synthetic', 'marked_by': by, 'on': datetime.date.today().isoformat()}
    p.parent.mkdir(exist_ok=True)
    p.write_text(json.dumps(m, indent=2) + '\n', encoding='utf-8')
    print(f'recorded: made-up data, confirmed by {by} → {p}')
    return m


def remember_name(ws, name):
    p = Path(ws) / MARK
    m = json.loads(p.read_text(encoding='utf-8'))
    if m.get('name') != name:
        m['name'] = name; p.write_text(json.dumps(m, indent=2) + '\n', encoding='utf-8')


def cmd_login(a):
    import getpass
    site = (a.site or SITE).rstrip('/')
    if sys.stdin.isatty():
        print(f'Create a token on {site}/account, then paste it here.')
        tok = getpass.getpass('Token: ').strip()
    else:
        tok = sys.stdin.readline().strip()
    if not tok.startswith('desnre_'):
        raise PublishError('that is not a DESNRE token — tokens start with desnre_')
    me = call('GET', '/api/me', tok, None, a.site)
    if keep_token(tok):
        print(f"signed in as @{me['username']} — the token is kept in your Keychain (DESNRE_TOKEN)")
    else:
        print(f"signed in as @{me['username']} — keep the token as the environment variable DESNRE_TOKEN (it is not stored on this computer)")
    print(f"your page: {me.get('page')}")


def cmd_logout(a):
    print('signed out — the token is removed from your Keychain' if forget_token() else 'no token was kept on this computer (unset DESNRE_TOKEN if you set it)')
    print(f"to stop the token working anywhere, revoke it on {(a.site or SITE).rstrip('/')}/account")


def cmd_whoami(a):
    _, me = signed_in(a.site)
    print(f"@{me['username']}" + (' (admin)' if me.get('admin') else '') + f" — your page: {me.get('page')}")


def cmd_create(a):
    ws = a.workspace
    if not is_workspace(ws):
        raise PublishError(f'{ws} is not an SDEM workspace (no layer files: a1-business.json, or business.json in the 0.20 form)')
    name = a.name or name_of(ws)
    target = None if a.dry_run else Target(a)   # signed in before anything is built
    if a.dry_run:
        model = model_for(ws, name, a.environment, a.scale, need_mark=False)
    else:
        confirm_made_up(ws, a.by, a.yes)
        model = model_for(ws, name, a.environment, a.scale)
    text = dumps(model)
    if len(text.encode('utf-8')) > MAX_BYTES:
        raise PublishError(f'the model is {len(text.encode("utf-8"))} bytes; the site takes at most {MAX_BYTES}')
    c = model['counts']
    print(f"checked: SDEM {model['source']['sdem']}, metamodel {model['source']['metamodel']}, sdem check clean")
    print(f"built:   {name} — {c['records']} records · {c['inner']} links inside layers · {c['mappings']} mappings" + (f" ({c['proposed']} proposed, drawn dashed)" if c.get('proposed') else ''))
    if a.dry_run or a.out:
        out = Path(a.out or f'desnre-model-{name}.json'); out.write_text(text, encoding='utf-8')
        print(f'written: {out}')
        if a.dry_run:
            print('dry run: nothing sent'); return
    try: live = call('GET', target.path(name) + '/workspace', target.send_tok, None, a.site)   # EL-08: what changes about extensions, against what is live
    except PublishError: live = None
    changes = extension_changes(live, model.get('workspace'))
    if changes:
        print('extensions — against what is live:\n  ' + '\n  '.join(changes))
        if not a.yes:
            if not sys.stdin.isatty(): raise PublishError('this publish changes the design\'s extensions (above) — confirm with --yes')
            if input('send it? [y/N] ').strip().lower() not in ('y', 'yes'): print('nothing sent'); return
    r = call('POST', target.path(name), target.send_tok, text, a.site)
    remember_name(ws, name)
    print(f"sent:    a draft — not public\npreview: {r.get('preview')}")
    if not a.no_open and sys.stdout.isatty():
        webbrowser.open(r.get('preview') or '')
    print(f"\nLook at every layer, then make it live:  sdem desnre publish {ws}" + (' --hero' if target.hero else ''))


_NONE = object()


def differs(local, web):
    """The fields where two versions of a record differ — attributes one by one — for a person to choose between."""
    if local is None or web is None:
        return ['the whole record (' + ('not in the workspace' if local is None else 'not on the site') + ')']
    keys = sorted((set(local) | set(web)) - {'attributes'})
    out = [f"{k}: workspace {json.dumps(local.get(k))} · web {json.dumps(web.get(k))}" for k in keys if local.get(k) != web.get(k)]
    la, wa = local.get('attributes') or {}, web.get('attributes') or {}
    out += [f"attributes.{k}: workspace {json.dumps(la.get(k))} · web {json.dumps(wa.get(k))}" for k in sorted(set(la) | set(wa)) if la.get(k) != wa.get(k)]
    return out


def layer_file(ws, code):
    """MIP-04: the file a layer lives in — the design's own (data.json, numbered as SDEM numbers the design) or 0.19's four."""
    if is_020(ws):
        from sdem import api
        x = next((l for l in (getattr(api, 'layers_in_use', lambda w: None)(ws) or []) if l['code'] == code), None)
        if x: return f"{x['id']}.json"
        raise PublishError(f'layer {code}: not a layer of this design')
    return FILES[LAYERS.index(code)]


def merge(ws, c, mode):
    """DW-53: a change set from the site, against the workspace as it is now. Each record it changes is compared with what it was on
    the site when the change was made (`before`): the same in the workspace — a clean merge; already as the web has it — nothing to
    do; changed in the workspace too — a conflict, for the person: --keep-local drops that record's change, --take-web applies it.
    Returns (the change set to apply, or None when nothing is left; the conflicts, each (record, [differences]))."""
    bf = c.get('before') or {}
    if c['layer'] == 'profile':
        f = Path(ws) / 'sdem-profile.json'
        local = json.loads(f.read_text(encoding='utf-8')) if f.exists() else None
        if local == c['profile']: return None, []
        was = bf.get('profile', _NONE)
        if was is not _NONE and local != was:
            return (c if mode == 'take-web' else None), [('sdem-profile.json', ['the profile was changed in the workspace and on the web'])]
        return c, []
    data = json.loads((Path(ws) / layer_file(ws, c['layer'])).read_text(encoding='utf-8'))
    byid = {r['id']: r for r in data.get('instances', [])}
    rels = data.get('relationships', [])
    has = lambda x: any((y['source'], y['kind'], y['target']) == (x['source'], x['kind'], x['target']) for y in rels)
    keep, conflicts = [], []
    for ch in c.get('changes', []):
        rid, web = ch['record']['id'], ch['record']
        local, was = byid.get(rid), (bf.get('records') or {}).get(rid, _NONE)
        if local == web: continue                                   # already in the workspace
        if was is not _NONE and local != was:                       # changed on both sides
            conflicts.append((rid, differs(local, web)))
            if mode != 'take-web': continue
        op = ch['op']
        if local is None and op != 'add': op = 'add'                # the web's version wins: put it back
        if local is not None and op == 'add': op = 'update'
        keep.append({**ch, 'op': op})
    r = c.get('relationships') or {}
    add = [x for x in r.get('add', []) if not has(x)]
    remove = [x for x in r.get('remove', []) if has(x)]
    if not keep and not add and not remove: return None, conflicts
    return {**c, 'changes': keep, 'relationships': {'add': add, 'remove': remove}}, conflicts


def pull_profile(ws, c, person, a, tok, me, name):
    """DW-32: a change to the organisation's profile — written to sdem-profile.json, checked by SDEM (sdem profile check), and taken up
    with sdem profile adopt, which records it as the person's decision. If SDEM refuses it, the file is put back as it was."""
    f = Path(ws) / 'sdem-profile.json'
    old = f.read_bytes() if f.exists() else None
    def restore():
        if old is None: f.unlink(missing_ok=True)
        else: f.write_bytes(old)
    f.write_text(json.dumps(c['profile'], indent=2, ensure_ascii=False) + '\n', encoding='utf-8')
    r = run_sdem(ws, ['profile', 'check', '--workspace', str(ws), '--json'])
    try: ck = json.loads(r.stdout)
    except ValueError: ck = {'ok': False, 'issues': [(r.stderr or r.stdout).strip()[-400:]]}
    if not ck.get('ok'):
        restore()
        raise PublishError(f"{c['id']} (profile: {c['reason']}) was refused by SDEM — nothing more pulled:\n  " + '\n  '.join(ck.get('issues', [])[:5]))
    if not (Path(ws) / 'workspace.json').exists():   # a folder sdem new did not start (the bundled examples): nothing to record the adoption in
        if a.dry_run:
            restore(); print(f"would write {c['id']} (profile: {c['reason']}) — checked; not adopted: {ws} has no workspace.json"); return 1
        call('POST', f"/api/u/{me['username']}/{name}/changes/{c['id']}", tok, json.dumps({'action': 'pulled', 'result': 'profile written and checked; not adopted (no workspace.json)'}), a.site)
        print(f"applied {c['id']} (profile: {c['reason']}) — sdem-profile.json written and checked by SDEM; NOT adopted: {ws} has no workspace.json (sdem new starts one), so no decision is recorded")
        return 1
    args = ['profile', 'adopt', '--workspace', str(ws), '--person', person, '--reason', c['reason'], '--json'] + (['--dry-run'] if a.dry_run else [])
    r = run_sdem(ws, args)
    try: out = json.loads(r.stdout)
    except ValueError: out = {}
    if r.returncode != 0 or a.dry_run:
        restore()
        if r.returncode != 0:
            raise PublishError(f"{c['id']} (profile: {c['reason']}) could not be adopted — nothing more pulled:\n  " + (r.stderr or r.stdout).strip()[-400:])
        print(f"would apply {c['id']} (profile: {c['reason']}) with sdem profile adopt"); return 1
    dec = out.get('decision', '?')
    call('POST', f"/api/u/{me['username']}/{name}/changes/{c['id']}", tok, json.dumps({'action': 'pulled', 'result': f'profile adopted, decision {dec}'}), a.site)
    print(f"applied {c['id']} (profile: {c['reason']}) — sdem-profile.json written, adopted, decision {dec}")
    return 1


def cmd_pull(a):
    """DW-24: the change sets accepted on the workbench, applied to the workspace with SDEM's own `sdem change propose` — so the
    workspace records each change and its impact as usual — then marked pulled on the site. Stops at the first one SDEM refuses."""
    import tempfile
    ws = a.workspace
    if not is_workspace(ws):
        raise PublishError(f'{ws} is not an SDEM workspace (no layer files: a1-business.json, or business.json in the 0.20 form)')
    if is_020(ws):   # DL-23: the workbench's changes speak the site's four plates — applying them to a 0.20 workspace comes later
        raise PublishError(f'{ws} is in SDEM 0.20\'s form: pulling the workbench\'s changes into it is not supported yet — '
                           'publishing works (as 0.19 held it); apply the changes with sdem change propose meanwhile')
    tok, me = signed_in(a.site)
    name = a.name or name_of(ws)
    items = call('GET', f"/api/u/{me['username']}/{name}/changes", tok, None, a.site).get('items', [])
    todo = sorted([c for c in items if c.get('status') == 'accepted'], key=lambda c: c.get('accepted_at', ''))
    if not todo:
        print(f'nothing to pull — no accepted change sets for {name}'); return
    person = (a.by or who()).strip() or me['username']
    mode = 'keep-local' if a.keep_local else 'take-web' if a.take_web else None
    done = 0
    for c in todo:
        todo_cs, conflicts = merge(ws, c, mode)
        if conflicts and not mode:
            raise PublishError(f"{c['id']} ({c['layer']}: {c['reason']}) changes what was also changed in {ws} since — nothing more pulled. Choose, then pull again:\n"
                               + '\n'.join(f'  {rid}:\n    ' + '\n    '.join(d) for rid, d in conflicts)
                               + f'\n  sdem desnre pull {ws} --keep-local   keep the workspace\'s version of these, take the rest'
                               + f'\n  sdem desnre pull {ws} --take-web     the web\'s version wins')
        note = f" ({len(conflicts)} conflict(s): {'kept the workspace' if mode == 'keep-local' else 'the web won'})" if conflicts else ''
        if todo_cs is None:   # nothing left to do: already in the workspace, or every change kept local
            if a.dry_run: print(f"would mark {c['id']} pulled — already in the workspace{note}"); continue
            call('POST', f"/api/u/{me['username']}/{name}/changes/{c['id']}", tok, json.dumps({'action': 'pulled', 'result': 'already in the workspace' + note}), a.site)
            print(f"{c['id']} ({c['layer']}: {c['reason']}) — already in the workspace{note}; marked pulled"); done += 1; continue
        if c.get('layer') == 'profile':
            done += pull_profile(ws, todo_cs, person, a, tok, me, name); continue
        cs = {'layer': c['layer'], 'reason': c['reason'], 'changes': todo_cs['changes'], 'relationships': todo_cs['relationships']}
        with tempfile.NamedTemporaryFile('w', suffix='.json', delete=False, encoding='utf-8') as fh:
            json.dump(cs, fh); path = fh.name
        try:
            args = ['change', 'propose', path, '--workspace', str(ws), '--agent', 'architect', '--person', person, '--json'] + (['--dry-run'] if a.dry_run else [])
            r = run_sdem(ws, args)
            try: out = json.loads(r.stdout)
            except ValueError: out = {'error': {'message': (r.stderr or r.stdout).strip()[-400:]}}
        finally:
            os.unlink(path)
        if out.get('error'):
            e = out['error']
            raise PublishError(f"{c['id']} ({c['layer']}: {c['reason']}) was refused by SDEM — nothing more pulled:\n  {e.get('message', '')}\n  " + '\n  '.join(e.get('details', [])[:5]))
        csid = (out.get('change_set') or {}).get('id', '?'); ev = (out.get('event') or {}).get('id', '?')
        if a.dry_run:
            print(f"would apply {c['id']} ({c['layer']}: {c['reason']}) as {csid}, event {ev}")
        else:
            call('POST', f"/api/u/{me['username']}/{name}/changes/{c['id']}", tok, json.dumps({'action': 'pulled', 'result': f'{csid}, event {ev}{note}'}), a.site)
            print(f"applied {c['id']} ({c['layer']}: {c['reason']}) — {csid}, event {ev}{note}")
        done += 1
    if a.dry_run:
        print('dry run: nothing changed'); return
    print(f'\n{done} change set(s) pulled into {ws} — the workspace now has what the site shows. Commit it to git.'
          + ('' if not mode else f' Where you kept your own version, publish again to put it on the site: sdem desnre create {ws}, then sdem desnre publish {name}'))


def cmd_publish(a):
    t = Target(a)
    name = name_of(a.target)
    r = call('POST', t.path(name) + '/approve', t.live_tok, json.dumps({'force': True} if getattr(a, 'force', False) else {}), a.site)
    print(f"live:    {r.get('url')}" + ('  (the version it replaces is kept)' if r.get('previous_kept') else ''))
    if r.get('page'):
        print(f"your page: {r['page']}")


def cmd_list(a):
    if a.hero:
        r = call('GET', '/api/models', None, None, a.site)
    else:
        user = a.user or signed_in(a.site)[1]['username']
        r = call('GET', f'/api/u/{user}', None, None, a.site)
    rows = r.get('items', [])
    if a.json:
        print(json.dumps(r, indent=2)); return
    print(f'{len(rows)} live model(s)' + (':' if rows else ''))
    for m in rows:
        when = str(m.get('published_at') or m.get('published') or '?')[:10]
        print(f"  {m['name']:<24} {m.get('workspace', '')}  SDEM {m.get('sdem', '?')}  {m.get('records', '?')} records  published {when}")


def cmd_remove(a):
    t = Target(a)
    name = name_of(a.target)
    call('DELETE', t.path(name), t.live_tok, None, a.site)
    print(f'{name} taken off ' + ('the hero page' if t.hero else 'your page'))


def main(argv=None):
    argv = sys.argv[1:] if argv is None else list(argv)
    if argv[:1] == ['--manifest']:   # EXT-05: how SDEM (sdem extensions) recognises it
        print(json.dumps(MANIFEST, indent=2)); return 0
    ap = argparse.ArgumentParser(prog='sdem desnre', description=__doc__.split('\n\n')[0], formatter_class=argparse.RawDescriptionHelpFormatter,
                                 epilog=__doc__.split('\n\n')[1])
    ap.add_argument('--version', action='version', version=GENERATOR)
    sub = ap.add_subparsers(dest='command', required=True, metavar='{login,create,publish,pull,list,remove,whoami,logout}')
    p = sub.add_parser('login', help='sign in with a token from your account page (kept in your Keychain)'); p.add_argument('--site'); p.set_defaults(fn=cmd_login)
    p = sub.add_parser('create', help='check, build and send a workspace as a draft (not public)')
    p.add_argument('workspace')
    p.add_argument('--name', help="the model's name on the site (default: the workspace folder's name)")
    p.add_argument('--by', help='who confirms it is made-up data (default: your git user name)')
    p.add_argument('--yes', action='store_true', help='confirm it is made-up data without being asked')
    p.add_argument('--dry-run', action='store_true', help='check and build; write the model; send nothing')
    p.add_argument('-o', '--out', help='also write the model here (default for --dry-run: desnre-model-<name>.json)')
    p.add_argument('--no-open', action='store_true', help='do not open the preview in the browser')
    p.add_argument('--environment', default='production', help="the deployment environment A4 shows (default production; 'all' for every one)")
    p.add_argument('--scale', type=float, default=0.5, help='shape size; 0.5 fits about 70 records')
    p.add_argument('--hero', action='store_true', help="the hero page, not your own (the site owner only)")
    p.add_argument('--site', help=f'the site (default $DESNRE_SITE or {SITE})'); p.set_defaults(fn=cmd_create)
    for name, fn, h in (('publish', cmd_publish, 'make the draft live on your page'), ('remove', cmd_remove, 'take a model off your page')):
        p = sub.add_parser(name, help=h); p.add_argument('target', help='the workspace folder, or the model name')
        p.add_argument('--hero', action='store_true', help='the hero page (the site owner only)'); p.add_argument('--site'); p.set_defaults(fn=fn)
        if name == 'publish': p.add_argument('--force', action='store_true', help='replace the site\'s design even though it has changes made on the workbench you have not pulled (they are lost)')
    p = sub.add_parser('list', help='your live models'); p.add_argument('--user', help="someone else's page"); p.add_argument('--hero', action='store_true', help="the hero page's")
    p.add_argument('--json', action='store_true'); p.add_argument('--site'); p.set_defaults(fn=cmd_list)
    p = sub.add_parser('pull', help='apply the change sets accepted on the workbench to the workspace (sdem change propose)')
    p.add_argument('workspace'); p.add_argument('--name', help="the model's name on the site (default: the workspace's)")
    p.add_argument('--by', help='the person recorded with each change (default: your git user name)')
    p.add_argument('--dry-run', action='store_true', help='check each change set with SDEM; change nothing'); p.add_argument('--site'); p.set_defaults(fn=cmd_pull)
    g = p.add_mutually_exclusive_group()
    g.add_argument('--keep-local', action='store_true', help='where a record was changed in the workspace and on the web: keep the workspace\'s')
    g.add_argument('--take-web', action='store_true', help='where a record was changed in the workspace and on the web: the web\'s version wins')
    p = sub.add_parser('whoami', help='who you are signed in as'); p.add_argument('--site'); p.set_defaults(fn=cmd_whoami)
    p = sub.add_parser('logout', help='remove the token from this computer'); p.add_argument('--site'); p.set_defaults(fn=cmd_logout)
    a = ap.parse_args(argv)
    try:
        a.fn(a)
    except PublishError as e:
        print(f'sdem desnre: {e}', file=sys.stderr)
        return 1
    return 0


def entry():   # the installed command, sdem-desnre
    sys.exit(main())


if __name__ == '__main__':
    entry()
