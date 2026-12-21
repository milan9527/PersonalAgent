import { readFileSync } from 'node:fs';
import { defineConfig } from 'vite';
import { viteSingleFile } from 'vite-plugin-singlefile';

import { capabilityCatalog } from '../harness/calendar-tools.mjs';

const licenses = [
  ['bootstrap-icons','LICENSE','https://icons.getbootstrap.com/'],
  ['chrono-node', 'LICENSE.txt', 'https://github.com/wanasit/chrono/tree/v2.10.3'],
  ['ical.js', 'LICENSE', 'https://www.npmjs.com/package/ical.js/v/2.2.1'],
  ['idb', 'LICENSE', 'https://github.com/jakearchibald/idb']
];

export default defineConfig({
  build: { outDir: '../dist', emptyOutDir: true },
  define: { __CAPABILITIES__: JSON.stringify(capabilityCatalog()) },
  server: { proxy: { '/api': 'http://127.0.0.1:8081' } },
  plugins: [
    viteSingleFile(),
    {
      name: 'include-third-party-notices',
      apply: 'build',
      transformIndexHtml() {
        const notices = licenses.map(([name, file, source]) =>
          name + '\n' + source + '\n' + readFileSync(new URL('../node_modules/' + name + '/' + file, import.meta.url), 'utf8'));
        return [{ tag: 'script', attrs: { type: 'text/plain', id: 'third-party-notices' }, children: notices.join('\n\n') }];
      }
    }
  ]
});
