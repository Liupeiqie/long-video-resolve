// One single-threaded libass binary for macOS and Windows. No native font provider.
'use strict';
const fs = require('node:fs');
const path = require('node:path');
const readline = require('node:readline');
const dir = path.resolve(__dirname, '../assets/core');
global.self = {location:{href:'file:///ffmpeg-core.js'}};
const create = require(path.join(dir,'ffmpeg-core.js'));
const wasmBinary = fs.readFileSync(path.join(dir,'ffmpeg-core.wasm'));
async function main() {
  const core = await create({wasmBinary});
  const mem = core.FS;
  mem.mkdir('/fonts');
  const lines = readline.createInterface({input:process.stdin, crlfDelay:Infinity});
  for await (const line of lines) {
    try {
      const r = JSON.parse(line);
      const log = [];
      core.reset();
      core.setLogger(({message}) => log.push(message));
      core.setTimeout(30000);
      for (const f of mem.readdir('/fonts')) if (f !== '.' && f !== '..') mem.unlink('/fonts/'+f);
      for (const f of r.faces) mem.writeFile('/fonts/'+path.basename(f),fs.readFileSync(f));
      // The vector bar inherits a face even with no glyphs. Give it a real
      // packaged face; individual text runs retain their exact override.
      const first = r.ass.match(/\\fn(RC19Title\w+)/)[1];
      const sheet = r.ass.replace(/^Style: Title,[^,]+,/m,'Style: Title,'+first+',');
      mem.writeFile('/sample.ass','\ufeff'+sheet);
      const code=core.exec('-hide_banner','-f','lavfi','-i',
        'color=c=black@0.0:s='+r.size.join('x')+',format=rgba',
        '-vf','ass=sample.ass:fontsdir=fonts:alpha=1','-frames:v','1',
        '-threads','1','-pix_fmt','rgba','-update','1','result.png');
      const problem=log.find(x=>/Glyph 0x[0-9a-f]+ not found|failed to find|failed to load font/i.test(x));
      if (code!==0 || problem) throw Error(problem || log.slice(-10).join('\n'));
      const chosen=log.filter(x=>x.includes('fontselect:'));
      for (const face of new Set(Array.from(r.ass.matchAll(/\\fn(RC19Title\w+)/g), m=>m[1]))) {
        if (!chosen.some(x=>x.includes('('+face+',') && x.includes('-> '+face+',')))
          throw Error('Font identity not confirmed: '+face+' '+chosen.join(' '));
      }
      fs.writeFileSync(r.out,mem.readFile('/result.png'));
      mem.unlink('/result.png');
      console.log(JSON.stringify({ok:true,chosen}));
    } catch(e) {
      console.log(JSON.stringify({ok:false,error:String(e)}));
    }
  }
}
main().catch(e=>{console.error(e.message);process.exitCode=1});
