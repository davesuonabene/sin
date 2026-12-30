import { spawnSync } from 'node:child_process';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const repoRoot = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const isWin = process.platform === 'win32';
const venvPython = isWin
  ? path.join(repoRoot, '.venv', 'Scripts', 'python.exe')
  : path.join(repoRoot, '.venv', 'bin', 'python');

const envPython = process.env.SIN_PYTHON?.trim();
let pythonBin;
if (envPython) {
  pythonBin = envPython;
} else if (fs.existsSync(venvPython)) {
  pythonBin = venvPython;
} else {
  pythonBin = isWin ? 'python' : 'python3';
  console.error(`[run-python] .venv not found at ${venvPython}; falling back to '${pythonBin}' (Rubber Band may be unavailable).`);
}

const args = process.argv.slice(2);
const result = spawnSync(pythonBin, args, { stdio: 'inherit', cwd: process.cwd(), env: process.env });
if (result.error) {
  console.error(`[run-python] Failed to launch '${pythonBin}': ${result.error.message}`);
  process.exit(1);
}
if (result.signal) {
  process.kill(process.pid, result.signal);
}
process.exit(result.status ?? 1);
