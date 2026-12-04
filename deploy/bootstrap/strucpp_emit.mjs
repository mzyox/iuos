import { createHash } from 'node:crypto';
import { cpSync, mkdirSync, readFileSync, writeFileSync } from 'node:fs';
import { join } from 'node:path';
import { pathToFileURL } from 'node:url';

const [compilerDir, sourcePath, outDir, modbusPath] = process.argv.slice(2);
const { compile } = await import(pathToFileURL(join(compilerDir, 'dist/index.js')).href);
const original = readFileSync(sourcePath, 'utf8');
const tokens = original.replace(/\/\*[\s\S]*?\*\/|\(\*[\s\S]*?\*\)|\/\/[^\r\n]*|'(?:\$[^\r\n]|[^'$])*'/g, ' ');
let source = original;
if (!/\bCONFIGURATION\s+\w+/i.test(tokens)) {
  const programs = [...tokens.matchAll(/^\s*PROGRAM\s+([A-Z_]\w*)\b/gim)].map((match) => match[1]);
  if (!programs.length) throw new Error('Structured Text must declare a PROGRAM or CONFIGURATION');
  let imageProgram = '', imageInst = '';
  const mapped = /^PROGRAM IUOS_[0-9a-f]{24}\nVAR\n    MachineReady AT %MX/.test(original);
  if (modbusPath && (mapped || !/\bAT\s+%[QMI][WX]\d/i.test(tokens))) {
    const map = JSON.parse(readFileSync(modbusPath, 'utf8')).buffer_mapping ?? {};
    const hr = map.holding_registers ?? {}, coils = map.coils ?? {};
    const decls = [];
    for (let i = 0; i < (coils.qx_bits ?? 0); i++) decls.push(`    IUOS_QX${i} AT %QX${Math.floor(i / 8)}.${i % 8} : BOOL;`);
    for (let i = 0; i < (coils.mx_bits ?? 0); i++) decls.push(`    IUOS_MX${i} AT %MX${Math.floor(i / 8)}.${i % 8} : BOOL;`);
    for (let i = 0; i < (hr.qw_count ?? 0); i++) decls.push(`    IUOS_QW${i} AT %QW${i} : UINT;`);
    for (let i = 0; i < (hr.mw_count ?? 0); i++) decls.push(`    IUOS_MW${i} AT %MW${i} : UINT;`);
    if (mapped) {
      // OpenPLC requires a backing variable for every address in a contiguous read.
      // Reserve holes without adding a task, executable statements or duplicate locations.
      const used = new Set([...tokens.matchAll(/\bAT\s+(%[QM][WX]\d+(?:\.\d+)?)\b/gi)].map(m => m[1].toUpperCase()));
      const padding = decls.filter(line => !used.has(line.split(' AT ')[1].split(' ')[0]));
      const end = source.indexOf('\nEND_VAR', source.lastIndexOf('\nVAR\n'));
      if (end < 0) throw new Error('Missing mapped variable block');
      if (padding.length) source = source.slice(0, end) + '\n' + padding.join('\n') + source.slice(end);
    } else if (decls.length) {
      imageProgram = '\nPROGRAM IUOS_ModbusImage\nVAR\n' + decls.join('\n') + '\nEND_VAR\nEND_PROGRAM\n';
      imageInst = 'PROGRAM Img0 WITH Task0 : IUOS_ModbusImage;\n';
    }
  }
  const instances = programs.map((name, index) => `PROGRAM Inst${index} WITH Task0 : ${name};\n`).join('');
  source += imageProgram + '\nCONFIGURATION Config0\nRESOURCE Res0 ON PLC\n'
    + 'TASK Task0(INTERVAL := T#20ms, PRIORITY := 0);\n' + instances
    + imageInst + 'END_RESOURCE\nEND_CONFIGURATION\n';
}
const md5 = createHash('md5').update(original).digest('hex');
const result = compile(source, { headerFileName: 'generated.hpp', fileName: 'program.st', debug: true, md5 });
if (!result.success) throw new Error(JSON.stringify(result.errors));
mkdirSync(outDir, { recursive: true });
for (const file of result.cppFiles) writeFileSync(join(outDir, file.name), file.content);
writeFileSync(join(outDir, 'generated.hpp'), result.headerCode);
writeFileSync(join(outDir, 'generated_debug.cpp'), result.debugTableCpp);
writeFileSync(join(outDir, 'debug-map.json'), JSON.stringify(result.debugMap));
writeFileSync(join(outDir, 'defines.h'), '#pragma once\n#define PROGRAM_MD5 "' + md5 + '"\n');
cpSync(join(compilerDir, 'src/runtime/include'), join(outDir, 'strucpp_runtime/include'), { recursive: true });
