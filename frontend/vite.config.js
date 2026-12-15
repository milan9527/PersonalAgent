import { readFileSync } from 'node:fs';
import { defineConfig } from 'vite';
import { viteSingleFile } from 'vite-plugin-singlefile';
import qrcode from 'qrcode-generator';

import { capabilityCatalog } from '../harness/calendar-tools.mjs';

const {versionName} = JSON.parse(readFileSync(new URL('../android/release.json', import.meta.url), 'utf8'));
const apkPath = '/android/personal-assistant-' + versionName + '.apk';
const androidApk = 'https://agent.zhangwangshu.com' + apkPath;
// Version 1.0.1 opens other HTTPS origins in the system browser for downloading.
const legacyApk = 'https://drxf61w7bzc67.cloudfront.net' + apkPath;
const androidQr = qrcode(0, 'M');
androidQr.addData(androidApk);
androidQr.make();
const qrImage = androidQr.createDataURL(6, 24);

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
    {
      name: 'android-download',
      transformIndexHtml: {
        order: 'pre',
        handler: html => html.replaceAll('__ANDROID_APK__', androidApk).replaceAll('__ANDROID_LEGACY_APK__', legacyApk).replaceAll('__ANDROID_QR__', qrImage)
      }
    },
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
