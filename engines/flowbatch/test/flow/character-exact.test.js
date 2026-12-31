import test from 'node:test';
import assert from 'node:assert/strict';
import { FlowDriver } from '../../src/flow/driver.js';

function picker(titles) {
  const clicked = [];
  const driver = Object.create(FlowDriver.prototype);
  driver.openAssetLibrary = async () => {};
  driver.closeAssetLibrary = async () => true;
  driver.pickerIsOpen = async () => false;
  driver.find = async () => ({ locator: { fill: async () => {} } });
  driver.selectors = { candidates: () => ['item'] };
  driver.page = {
    keyboard: { press: async () => {} },
    locator: () => ({
      count: async () => titles.length,
      nth: (i) => ({
        locator: () => ({ first: () => ({ innerText: async () => titles[i] }) }),
        click: async () => clicked.push(titles[i]),
      }),
    }),
  };
  return { driver, clicked };
}

test('CH_JOE never selects only available child/older variants', async () => {
  const { driver, clicked } = picker(['CH_JOE_11', 'CH_JOE_50S']);
  assert.equal(await driver.attachExistingAsset('CH_JOE'), false);
  assert.deepEqual(clicked, []);
});

test('CH_JOE chooses exact adult filename after child search hit', async () => {
  const { driver, clicked } = picker(['CH_JOE_11', 'CH_JOE.png']);
  assert.equal(await driver.attachExistingAsset('CH_JOE'), true);
  assert.deepEqual(clicked, ['CH_JOE.png']);
});

test('ambiguous exact character names fail without clicking', async () => {
  const { driver, clicked } = picker(['CH_JOE', 'CH_JOE.png']);
  await assert.rejects(driver.attachExistingAsset('CH_JOE'), /More than one/);
  assert.deepEqual(clicked, []);
});

test('non-character lookup keeps existing fallback behaviour', async () => {
  const { driver, clicked } = picker(['Kitchen photo']);
  assert.equal(await driver.attachExistingAsset('BG_KITCHEN'), true);
  assert.deepEqual(clicked, ['Kitchen photo']);
});
