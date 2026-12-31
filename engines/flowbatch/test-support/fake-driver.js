export function makeDriver(overrides = {}) {
  const calls = [];
  let lastSnapshot = { entries: [], selector: 'grid' };
  const driver = {
    calls,
    openProject: async () => {},
    goto: async () => {},
    looksSignedIn: async () => 'in',
    ensureProject: async () => {},
    applyGenerationSettings: async () => {},
    reload: async () => {},
    clearComposerForNextItem: async () => true,
    clearPrompt: async () => {},
    typePrompt: async () => {},
    mentionReferences: async () => {},
    setPrompt: async () => {},
    addReferences: async () => {},
    waitForGridToSettle: async () => ({ entries: [], selector: 'grid' }),
    generate: async () => {},
    waitForNewAssets: async () => ({ added: [], selector: 'grid' }),
    snapshotAssets: async () => lastSnapshot,
    fetchAssetBytes: async () => null,
    downloadAsset: async () => ({ method: 'export' }),
    convertToPng: async () => false,
    captureAssetEditUrl: async () => null,
    dumpDebug: async () => null,
    ...overrides,
  };

  for (const [name, value] of Object.entries(driver)) {
    if (typeof value !== 'function') continue;
    driver[name] = async (...args) => {
      calls.push({ name, args });
      const res = await value(...args);
      if (name === 'waitForNewAssets' && res && Array.isArray(res.added)) {
        lastSnapshot = { entries: res.added, selector: res.selector ?? 'grid' };
      }
      return res;
    };
  }
  return driver;
}

export function callsNamed(driver, name) {
  return driver.calls.filter((call) => call.name === name);
}
