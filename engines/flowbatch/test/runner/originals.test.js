import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';

import { keepUpscaled } from '../../src/runner/originals.js';
import { makeTempDir, removeDir } from '../../test-support/tmp.js';

test('the upscaled picture takes the name, the original is kept aside', (t) => {
  const dir = makeTempDir();
  t.after(() => removeDir(dir));
  const images = path.join(dir, 'images');
  const originals = path.join(dir, 'images_original');
  fs.mkdirSync(images);
  fs.mkdirSync(originals);
  const original = path.join(images, 'S01_01.png');
  const upscaled = path.join(originals, 'S01_01_2k.png');
  fs.writeFileSync(original, 'MASTER');
  fs.writeFileSync(upscaled, 'UPSCALED');

  const kept = keepUpscaled({ original, upscaled, originalsDir: originals });

  assert.equal(kept, original);
  assert.equal(fs.readFileSync(original, 'utf8'), 'UPSCALED');
  assert.equal(fs.readFileSync(path.join(originals, 'S01_01.png'), 'utf8'), 'MASTER');
  assert.deepEqual(fs.readdirSync(images), ['S01_01.png']);
  assert.deepEqual(fs.readdirSync(originals), ['S01_01.png']);
});
