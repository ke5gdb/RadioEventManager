// Checks every browser ES module (rem/web/static/js, rem_shared/static; vendor/ excluded):
//   1. it parses as a *module* (plain `node --check file.js` does NOT catch all errors here), and
//   2. every named import resolves to a file that actually exports that name.
// Run: node --experimental-vm-modules scripts/check_js.mjs   (exit code 1 on any problem)
import fs from 'node:fs';
import path from 'node:path';
import vm from 'node:vm';
import { fileURLToPath } from 'node:url';

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const resolveSpec = (spec, from) =>
  spec.startsWith('/shared/') ? path.join(root, 'rem_shared/static', spec.slice(8))
  : spec.startsWith('/static/') ? path.join(root, 'rem/web/static', spec.slice(8))
  : spec.startsWith('.') ? path.resolve(path.dirname(from), spec) : null;

const files = [];
const walk = (dir) => {
  for (const name of fs.readdirSync(dir)) {
    const p = path.join(dir, name);
    if (fs.statSync(p).isDirectory()) { if (name !== 'vendor') walk(p); }
    else if (p.endsWith('.js')) files.push(p);
  }
};
walk(path.join(root, 'rem/web/static/js'));
walk(path.join(root, 'rem_shared/static'));

const exportsOf = (p) => {
  const src = fs.readFileSync(p, 'utf8');
  const names = new Set();
  for (const m of src.matchAll(/export\s+(?:async\s+)?(?:function\*?|const|let|var|class)\s+([A-Za-z_$][\w$]*)/g)) names.add(m[1]);
  for (const m of src.matchAll(/export\s*\{([^}]*)\}/g)) {
    for (const part of m[1].split(',')) {
      const [orig, alias] = part.trim().split(/\s+as\s+/);
      if (orig) names.add((alias || orig).trim());
    }
  }
  if (/export\s+default/.test(src)) names.add('default');
  return names;
};

const problems = [];
for (const file of files) {
  const rel = path.relative(root, file);
  const src = fs.readFileSync(file, 'utf8');
  try {
    new vm.SourceTextModule(src, { identifier: file });
  } catch (e) {
    problems.push(`SYNTAX ${rel}: ${e.message}`);
    continue;
  }
  const importRe = /import\s+(?:([\w$]+)\s*,?\s*)?(?:\{([^}]*)\})?\s*from\s*['"]([^'"]+)['"]/g;
  for (const m of src.matchAll(importRe)) {
    const target = resolveSpec(m[3], file);
    if (!target) continue;
    if (!fs.existsSync(target)) { problems.push(`MISSING FILE ${rel} -> ${m[3]}`); continue; }
    const exported = exportsOf(target);
    const wanted = (m[2] || '').split(',').map((s) => s.trim().split(/\s+as\s+/)[0].trim()).filter(Boolean);
    if (m[1]) wanted.push('default');
    for (const name of wanted) {
      if (!exported.has(name)) problems.push(`MISSING EXPORT ${rel} imports {${name}} from ${m[3]}`);
    }
  }
}

for (const p of problems) console.log(p);
console.log(`${files.length} modules checked, ${problems.length} problems`);
process.exit(problems.length ? 1 : 0);
