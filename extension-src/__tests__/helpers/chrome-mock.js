/**
 * Mock extension APIs for testing in Node.js. Like Chrome's, each call returns a promise
 * and also accepts a callback. Tests override individual functions where they need to.
 */

function area(changed) {
  let data = {};
  return {
    async get(keys) {
      const defaults = typeof keys === 'string' ? { [keys]: undefined }
        : Array.isArray(keys) ? Object.fromEntries(keys.map(k => [k, undefined])) : keys;
      const found = {};
      for (const [k, fallback] of Object.entries(defaults)) {
        const value = k in data ? data[k] : fallback;
        if (value !== undefined) found[k] = structuredClone(value);
      }
      return found;
    },
    async set(items) {
      const changes = Object.fromEntries(Object.entries(items)
        .map(([k, v]) => [k, structuredClone({ oldValue: data[k], newValue: v })]));
      Object.assign(data, structuredClone(items));
      changed?.emit(changes, 'local');
    },
    async remove(keys) { for (const k of [].concat(keys)) delete data[k]; },
    _clear() { data = {}; },
  };
}

function event() {
  const listeners = [];
  return {
    addListener: fn => listeners.push(fn),
    emit: (...args) => listeners.forEach(fn => fn(...args)),
    _clear() { listeners.length = 0; },
  };
}

const withCallback = fn => (...args) => {
  const callback = typeof args.at(-1) === 'function' ? args.pop() : null;
  const promise = Promise.resolve(fn(...args));
  if (callback) promise.then(callback);
  return promise;
};

const onChanged = event();

const chrome = {
  storage: { local: area(onChanged), session: area(), onChanged },
  runtime: {
    id: 'test-extension',
    lastError: null,
    sendMessage: withCallback(() => ({})),
    onConnect: event(), onMessage: event(), onInstalled: event(), onStartup: event(),
  },
  tabs: {
    query: withCallback(() => [{ id: 1, url: 'https://example.com' }]),
    get: async id => ({ id, windowId: 1, active: true }),
    sendMessage: async () => ({}),
    update: async () => {},
    captureVisibleTab: async () => 'data:image/jpeg;base64,c2hvdA==',
    onRemoved: event(),
  },
  alarms: {
    _set: new Map(),
    async create(name, info) { this._set.set(name, info); },
    async clear(name) { return this._set.delete(name); },
    onAlarm: event(),
  },
  permissions: { contains: async () => false, onAdded: event() },
  notifications: { create: async () => {} },
  action: { setBadgeText: async () => {}, setBadgeBackgroundColor: async () => {} },
  commands: { onCommand: event() },
  contextMenus: { onClicked: event(), removeAll: async () => {}, create() {} },
  scripting: { executeScript: async () => [{}] },
};

globalThis.chrome = chrome;

module.exports = chrome;
