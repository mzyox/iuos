import { createHash } from 'node:crypto';
import { mkdir, readFile, writeFile } from 'node:fs/promises';
import { stripTypeScriptTypes } from 'node:module';
import { Script } from 'node:vm';
import { icons } from './src/icons.ts';

const directory = new URL('./', import.meta.url);
const sources = ['types', 'twin_types', 'what_if_types', 'icons', 'api', 'markdown', 'render_materials', 'render_executions',
  'render_reports', 'render_cockpit', 'render_chat', 'twin_topology', 'render_what_if_metrics', 'render_what_if_tracks', 'render_what_if',
  'render_twin', 'twin_playback', 'what_if_controller', 'twin_controller', 'twin_controls', 'workstation_approvals', 'main'];
const read = (path) => readFile(new URL(path, directory), 'utf8');

function flatten(source, name) {
  const javascript = stripTypeScriptTypes(source, { mode: 'strip' });
  const dependencies = sources.slice(0, sources.indexOf(name)).join('|');
  const bundled = dependencies ? javascript.replace(
    new RegExp(`^import \\{[^\\n]+\\} from '\\./(?:${dependencies})\\.ts';[ \\t]*$`, 'gm'), '',
  ) : javascript;
  return bundled.replace(/^export (?=(?:async )?function |const )/gm, '').trim();
}

const [template, baseCss, whatIfCss, icon, ...input] = await Promise.all([
  read('index.html'), read('styles.css'), read('what_if.css'), readFile(new URL('assets/iuos-icon-v2.png', directory)),
  ...sources.map((name) => read(`src/${name}.ts`)),
]);
const css = baseCss + '\n' + whatIfCss;
const script = `\n'use strict';\n${input.map((source, index) => flatten(source, sources[index])).filter(Boolean).join('\n\n')}\n`;
new Script(script, { filename: 'IUOS cockpit' });
if (/<\/script/i.test(script) || /<\/style/i.test(css)) throw new Error('Unexpected closing tag in an inline asset.');
const hash = createHash('sha256').update(script.replace(/\r\n?/g, '\n')).digest('base64');
const html = template.replace('__IUOS_UI_HASH__', `'sha256-${hash}'`)
  .replace('__IUOS_ICON_URI__', `data:image/png;base64,${icon.toString('base64')}`)
  .replace(/<!-- icon:(\w+) -->/g, (_, name) => {
    if (!Object.hasOwn(icons, name)) throw new Error(`Unknown UI icon: ${name}`);
    return icons[name];
  })
  .replace('/* IUOS_STYLES */', () => css).replace('/* IUOS_SCRIPT */', () => script);
const output = new URL('dist/index.html', directory);
await mkdir(new URL('dist/', directory), { recursive: true });
await writeFile(output, html, 'utf8');
console.log(`Built desktop/ui/dist/index.html (${Buffer.byteLength(html)} bytes).`);
