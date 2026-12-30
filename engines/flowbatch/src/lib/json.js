import fs from 'node:fs';
import { ensureParent } from './paths.js';

export function readJson(filePath, { required = true } = {}) {
  if (!fs.existsSync(filePath)) {
    if (required) throw new Error(`File not found: ${filePath}`);
    return null;
  }
  // Editors on Windows commonly save JSON with a UTF-8 BOM, which JSON.parse
  // rejects outright. Strip it before parsing.
  const raw = fs.readFileSync(filePath, 'utf8').replace(/^\uFEFF/, '');
  try {
    return JSON.parse(raw);
  } catch (error) {
    throw new Error(`Invalid JSON in ${filePath}: ${error.message}`);
  }
}

/**
 * Write JSON atomically so an interrupted run cannot leave a truncated state file.
 */
export function writeJson(filePath, value) {
  ensureParent(filePath);
  const content = `${JSON.stringify(value, null, 2)}\n`;
  const tmp = `${filePath}.tmp`;
  fs.writeFileSync(tmp, content, 'utf8');
  for (let attempt = 0; attempt < 5; attempt++) {
    try {
      fs.renameSync(tmp, filePath);
      return;
    } catch (err) {
      if (err && (err.code === 'EPERM' || err.code === 'EBUSY')) {
        if (attempt < 4) {
          // Brief busy-wait before retrying Windows file lock
          const until = Date.now() + 30 * (attempt + 1);
          while (Date.now() < until) {}
          continue;
        }
        // Final fallback: write directly so transient rename locks don't abort a batch
        fs.writeFileSync(filePath, content, 'utf8');
        try { fs.unlinkSync(tmp); } catch {}
        return;
      }
      throw err;
    }
  }
}
