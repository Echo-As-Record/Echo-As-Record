// Observe a genuinely mounted, package-provided view. Synthetic bearer only on stdin.
const {spawn} = require('node:child_process');
const {once} = require('node:events');
const fs = require('node:fs/promises');
const {setTimeout: sleep} = require('node:timers/promises');
const [chrome, profile, origin, score] = process.argv.slice(2);
async function until(fn, label) {
  for (let n = 0; n < 180; n++) { const result = await fn(); if (result) return result; await sleep(70); }
  throw Error('Timeout: '+label);
}
(async () => {
  if (!/^http:\/\/127\.0\.0\.1:\d+$/.test(origin)) throw Error('Loopback required');
  const token = (await fs.readFile('/dev/stdin', 'utf8')).trim();
  const processChrome = spawn(chrome, ['--headless','--no-sandbox','--disable-gpu','--no-proxy-server',
    '--disable-background-networking','--disable-extensions','--remote-debugging-address=127.0.0.1',
    '--remote-debugging-port=0','--user-data-dir='+profile,'about:blank'], {stdio:'ignore'});
  const done = once(processChrome,'exit'); let ws;
  try {
    const port = await until(() => fs.readFile(profile+'/DevToolsActivePort','utf8')
      .then(x => x.split('\n')[0]).catch(() => null),'debugger');
    const tabs = await (await fetch('http://127.0.0.1:'+port+'/json/list')).json();
    ws = new WebSocket(tabs.find(x => x.type === 'page').webSocketDebuggerUrl); await once(ws,'open');
    let seq=0; const calls=new Map();
    ws.onmessage=e=>{const msg=JSON.parse(e.data); if(calls.has(msg.id)){calls.get(msg.id)(msg);calls.delete(msg.id);}};
    function send(method,params){const id=++seq; return new Promise(res=>{calls.set(id,res);ws.send(JSON.stringify({id,method,params}));});}
    async function page(expression){const msg=await send('Runtime.evaluate',{expression,returnByValue:true});return msg.result?.result.value;}
    await send('Page.navigate',{url:origin+'/results/?view=module&item=survey-view'});
    await until(()=>page("!!document.querySelector('#token')?.getClientRects().length"),'ordinary login');
    await page(`document.querySelector('#token').value=${JSON.stringify(token)};document.querySelector('#connect-form').requestSubmit()`);
    await until(()=>page(`!!document.querySelector('a[href*="item=survey-view"]')`),'module nav');
    await page(`document.querySelector('a[href*="item=survey-view"]').click()`);
    await until(()=>page(`document.querySelector('.survey-scores')?.textContent===${JSON.stringify(score)}`),'material result in mounted view');
  } finally { ws?.close(); processChrome.kill(); await done; }
})().catch(e=>{ console.error(e.message);process.exitCode=1; });
