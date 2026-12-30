import fs from 'node:fs';
import path from 'node:path';

/**
 * Put `from` at `to`, replacing it. Windows refuses a rename over a file that is
 * open for reading (the app serving the picture), where writing into it works.
 */
export function moveOver(from, to) {
  try {
    fs.renameSync(from, to);
  } catch {
    fs.copyFileSync(from, to);
    fs.rmSync(from, { force: true });
  }
}

/**
 * With a job's `originalsDir`, the outputs folder holds one file per picture: the
 * upscaled one, under the picture's own name. The original goes to
 * `originalsDir`. Returns the path of the file now in the outputs folder.
 */
export function keepUpscaled({ original, upscaled, originalsDir }) {
  fs.mkdirSync(originalsDir, { recursive: true });
  fs.copyFileSync(original, path.join(originalsDir, path.basename(original)));
  const finalPath = path.join(path.dirname(original), `${path.basename(original, path.extname(original))}.png`);
  moveOver(upscaled, finalPath);
  if (finalPath !== original) fs.rmSync(original, { force: true });
  return finalPath;
}
