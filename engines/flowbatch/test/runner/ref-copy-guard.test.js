import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';

import { collectKnownRefPaths, findRefCopy, runJob } from '../../src/runner/run.js';
import { RunState } from '../../src/runner/state.js';

function makeFakeSettings() {
  return {
    generation: { mode: 'image', aspectRatio: '16:9', outputs: 1, retries: 1, resetBetweenItems: 'clear' },
    timeouts: { generationMs: 5000, downloadMs: 1000 },
  };
}

function makeBaseDriver({ snapshotFn, waitFn, fetchFn }) {
  let generates = 0;
  return {
    get generates() {
      return generates;
    },
    async goto() {},
    async openProject() {},
    async looksSignedIn() {
      return 'in';
    },
    async ensureProject() {},
    async applyGenerationSettings() {},
    async reload() {},
    async clearComposerForNextItem() {
      return true;
    },
    async clearPrompt() {},
    async setPrompt() {},
    async typePrompt() {},
    async addReferences() {},
    async mentionReferences() {},
    async waitForGridToSettle() {
      return { selector: '.tile', entries: [] };
    },
    async generate() {
      generates += 1;
    },
    async waitForNewAssets(before, expected, opts) {
      return waitFn(before, expected, opts);
    },
    async snapshotAssets() {
      return snapshotFn();
    },
    async fetchAssetBytes(tileIndex, opts) {
      return fetchFn(tileIndex, opts);
    },
    async downloadAsset() {
      return { method: null };
    },
    async convertToPng() {
      return false;
    },
    async assetTitles() {
      return null;
    },
    async dumpDebug() {
      return null;
    },
  };
}

test('missing result key never falls back to stale tile index or regenerates', async () => {
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'fb-stale-idx-'));
  try {
    const outDir = path.join(tmp, 'images');
    fs.mkdirSync(outDir, { recursive: true });
    const unrelatedBytes = Buffer.from([137, 80, 78, 71, 13, 10, 26, 10, 99, 99, 99, 99]);
    let fetched = 0;
    const driver = makeBaseDriver({
      waitFn: async () => ({ selector: '.tile', added: [{ key: 'expected-key', index: 0 }] }),
      snapshotFn: async () => ({ selector: '.tile', entries: [{ key: 'unrelated-key', index: 0 }] }),
      fetchFn: async () => {
        fetched += 1;
        return unrelatedBytes;
      },
    });
    const job = {
      name: 'test-stale-idx',
      outputsDir: outDir,
      items: [{ id: 'S01', index: 0, outputName: 'S01', outputFile: 'S01.png', prompt: 'scene', refs: [], refNames: [] }],
    };
    const state = RunState.open(path.join(tmp, 'state.json'), { jobName: job.name, jobPath: path.join(tmp, 'job.json'), items: job.items, projectUrl: null });
    const res = await runJob({ job, driver, state, settings: makeFakeSettings(), options: { resume: true } });
    assert.equal(res.failed, 1);
    assert.equal(res.ok, 0);
    assert.equal(fetched, 0);
    assert.equal(driver.generates, 1);
    assert.equal(fs.existsSync(path.join(outDir, 'S01.png')), false);
  } finally {
    fs.rmSync(tmp, { recursive: true, force: true });
  }
});

test('exhausting reference-copy rejection does not regenerate a second time', async () => {
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'fb-ref-retry-'));
  try {
    const refsDir = path.join(tmp, 'refs');
    const outDir = path.join(tmp, 'images');
    fs.mkdirSync(refsDir, { recursive: true });
    fs.mkdirSync(outDir, { recursive: true });
    const refBytes = Buffer.from([137, 80, 78, 71, 13, 10, 26, 10, 1, 2, 3, 4]);
    fs.writeFileSync(path.join(refsDir, 'CH_LOU.png'), refBytes);
    const driver = makeBaseDriver({
      waitFn: async () => ({ selector: '.tile', added: [{ key: 'k1', index: 0 }] }),
      snapshotFn: async () => ({ selector: '.tile', entries: [{ key: 'k1', index: 0 }] }),
      fetchFn: async () => refBytes,
    });
    const job = {
      name: 'test-ref-retry',
      outputsDir: outDir,
      items: [{ id: 'S01', index: 0, outputName: 'S01', outputFile: 'S01.png', prompt: 'scene', refs: [], refNames: [], retries: 1 }],
    };
    const state = RunState.open(path.join(tmp, 'state.json'), { jobName: job.name, jobPath: path.join(tmp, 'job.json'), items: job.items, projectUrl: null });
    const res = await runJob({ job, driver, state, settings: makeFakeSettings(), options: { resume: true } });
    assert.equal(res.failed, 1);
    assert.equal(driver.generates, 1);
    assert.equal(fs.existsSync(path.join(outDir, 'S01.png')), false);
  } finally {
    fs.rmSync(tmp, { recursive: true, force: true });
  }
});

test('multi-output jobs reject reference copies and do not mark item done', async () => {
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'fb-ref-multi-'));
  try {
    const refsDir = path.join(tmp, 'refs');
    const outDir = path.join(tmp, 'images');
    fs.mkdirSync(refsDir, { recursive: true });
    fs.mkdirSync(outDir, { recursive: true });
    const refBytes = Buffer.from([137, 80, 78, 71, 13, 10, 26, 10, 5, 6, 7, 8]);
    fs.writeFileSync(path.join(refsDir, 'CH_LOU.png'), refBytes);
    const driver = makeBaseDriver({
      waitFn: async () => ({ selector: '.tile', added: [{ key: 'k1', index: 0 }, { key: 'k2', index: 1 }] }),
      snapshotFn: async () => ({ selector: '.tile', entries: [{ key: 'k1', index: 0 }, { key: 'k2', index: 1 }] }),
      fetchFn: async () => refBytes,
    });
    const job = {
      name: 'test-ref-multi',
      outputsDir: outDir,
      items: [{ id: 'S01', index: 0, outputName: 'S01', outputFile: 'S01.png', outputs: 2, prompt: 'scene', refs: [], refNames: [] }],
    };
    const state = RunState.open(path.join(tmp, 'state.json'), { jobName: job.name, jobPath: path.join(tmp, 'job.json'), items: job.items, projectUrl: null });
    const res = await runJob({ job, driver, state, settings: makeFakeSettings(), options: { resume: true } });
    assert.equal(res.failed, 1);
    assert.equal(res.ok, 0);
    assert.equal(driver.generates, 1);
    assert.deepEqual(fs.readdirSync(outDir), []);
  } finally {
    fs.rmSync(tmp, { recursive: true, force: true });
  }
});

test('findRefCopy catches an exact byte copy of a reference image', () => {
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'fb-ref-guard-'));
  try {
    const refsDir = path.join(tmp, 'refs');
    const outDir = path.join(tmp, 'images');
    fs.mkdirSync(refsDir, { recursive: true });
    fs.mkdirSync(outDir, { recursive: true });

    const refBytes = Buffer.from([137, 80, 78, 71, 13, 10, 26, 10, 1, 2, 3, 4]);
    const otherBytes = Buffer.from([137, 80, 78, 71, 13, 10, 26, 10, 9, 8, 7, 6]);
    const refFile = path.join(refsDir, 'CH_SHANE.png');
    const badDownload = path.join(outDir, 'S01_02.download');
    const goodDownload = path.join(outDir, 'S01_03.download');
    fs.writeFileSync(refFile, refBytes);
    fs.writeFileSync(badDownload, refBytes);
    fs.writeFileSync(goodDownload, otherBytes);

    const known = collectKnownRefPaths({ outputsDir: outDir }, { refs: [] });
    assert.deepEqual(known, [path.resolve(refFile)]);
    assert.equal(findRefCopy(badDownload, known), 'CH_SHANE.png');
    assert.equal(findRefCopy(goodDownload, known), null);
  } finally {
    fs.rmSync(tmp, { recursive: true, force: true });
  }
});

test('collectKnownRefPaths skips sibling scan when generating refs themselves', () => {
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'fb-ref-guard-'));
  try {
    const refsDir = path.join(tmp, 'refs');
    fs.mkdirSync(refsDir, { recursive: true });
    const refFile = path.join(refsDir, 'CH_SHANE.png');
    fs.writeFileSync(refFile, Buffer.from([1, 2, 3]));

    const known = collectKnownRefPaths({ outputsDir: refsDir, nameAssets: true }, { refs: [] });
    assert.deepEqual(known, []);
  } finally {
    fs.rmSync(tmp, { recursive: true, force: true });
  }
});
