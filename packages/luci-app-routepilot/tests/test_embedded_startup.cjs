const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const root = path.join(__dirname, '..');
const menu = require('../root/usr/share/luci/menu.d/luci-app-routepilot.json');
const entry = menu['admin/services/routepilot'].action.path;
const source = fs.readFileSync(
  path.join(root, 'htdocs/luci-static/resources/view', entry + '.js'),
  'utf8'
);
const origin = 'http://localhost';
const base = '/cgi-bin/luci/admin/services/routepilot';
async function check(stale, foreign) {
  let sheet,
    invalidations = 0,
    removals = 0,
    ready = false,
    started = false;
  const children = { cloudflare: {}, runtime: {}, overview: stale ? { title: '总览' } : {} };
  const tree = {
    children: { admin: { children: { services: { children: { routepilot: { children } } } } } }
  };
  const ui = {
    menu: {
      load: async () => tree,
      flushCache() {
        invalidations++;
      }
    }
  };
  const tabs = {
    style: {},
    querySelectorAll: () => [{ pathname: foreign ? '/cgi-bin/luci/admin/status' : base + '/overview' }],
    replaceChildren() {
      removals++;
    }
  };
  const document = {
    head: {
      querySelector: () => null,
      appendChild(el) {
        sheet = el;
      }
    },
    createElement: () => ({
      setAttribute(k, v) {
        this[k] = v;
      }
    }),
    querySelector: () => tabs
  };
  const view = new Function('view', 'rpc', 'L', 'window', 'document', 'ui', source)(
    { extend: (x) => x },
    { declare() {} },
    { resource: (s) => s, url: () => base },
    { location: { href: origin + base } },
    document,
    ui
  );
  view.loadPage = async () => {
    started = true;
    return 'loaded';
  };
  const loading = view.load().then((value) => {
    ready = true;
    return value;
  });
  await new Promise((resolve) => setImmediate(resolve));
  assert(started, 'Data must load concurrently with the stylesheet');
  assert.match(sheet.href, /routepilot\/style_[a-f0-9]{12}\.css$/);
  assert.equal(ready, false, 'An unstyled frame would show the old controls');
  assert.equal(invalidations, Number(stale));
  assert.equal(removals, Number(stale && !foreign));
  sheet.onload();
  assert.equal(await loading, 'loaded');
}
Promise.all([check(true, false), check(true, true), check(false, false)])
  .then(() => console.log('Embedded view waits for CSS and retires only stale imOK tabs'))
  .catch((err) => {
    console.error(err);
    process.exitCode = 1;
  });
