// Fully intercepted synthetic traffic. No dashboard, SSH or active browser profile required.
// Run with Playwright and Chromium installed via: node tests/test_web_session.cjs
const {chromium}=require("playwright");
const assert=require("node:assert/strict");
const {execFileSync}=require("node:child_process");
const js=execFileSync('python3',['-B','-c','import sys,types;sys.modules["lab_storage_view"]=types.SimpleNamespace(CSS="");sys.path.insert(0,"src/dashboard");import lab_web_assets as mod;print(mod.COMMON_JS)'],{encoding:'utf8',cwd:require('node:path').join(__dirname,'..')});
const html=body=>'<!doctype html><html><head>'+js+'</head><body><div class="wrap">'+body+'</div></body></html>';
const guest='<form method="post" action="/login"><input type="password" value="fixture" required><button name="action" value="login" type="submit">Log in</button></form>';
const signed='<div class="user-chip">Demo</div><form method="post" action="/logout"><input name="csrf" value="test" type="hidden"><button type="submit">Log out</button></form>';
(async()=>{
 const browser=await chromium.launch({executablePath:process.env.CHROMIUM_PATH,args:["--no-sandbox","--disable-background-networking","--no-proxy-server"]});
 try{
  for (const noCookie of [false,true]){
    const page=await browser.newPage({viewport:{height:824,width:390}});
    page.setDefaultTimeout(2000);
    let problems=[],logs=[];
    if(noCookie) await page.addInitScript(()=>Object.defineProperty(document,"cookie",{get:()=>"",set:()=>{}}));
    page.on('pageerror',e=>problems.push(e.message));
    await page.route("**/*", async r=>{
      const {pathname}=new URL(r.request().url()), req=r.request(),headers=req.headers();
      if(!req.url().startsWith('http://dashboard.invalid/'))return r.abort();
      const has=headers['x-lab-session']==='fixture-token'||(headers.cookie||'').includes('lab_sid=fixture-token');
      logs.push([pathname,req.method(),has,headers['x-lab-session-mode']]);
      if(req.method()==='POST'){
        const reply=pathname==='/login'?{'X-Lab-Redirect':'/account','X-Lab-Set-Sid':noCookie?'fixture-token':'CLEAR'}:{'X-Lab-Redirect':'/login','X-Lab-Set-Sid':'CLEAR','Set-Cookie':'lab_sid=; Path=/; Max-Age=0; HttpOnly; SameSite=Lax'};
        if(pathname==='/login'&&!noCookie)reply['Set-Cookie']='lab_sid=fixture-token; Path=/; HttpOnly; SameSite=Lax';
        return r.fulfill({status:200,headers:reply,body:''});
      }
      // Emulate the login redirect locally, keeping requests intercepted.
      if(pathname==='/account'&&!has) return r.fulfill({contentType:'text/html',body:'<script>location.replace("/login?next=%2Faccount")</script>'});
      return r.fulfill({contentType:'text/html',body:html(has?signed:guest)});
    });
    await page.goto('http://dashboard.invalid/login');
    await page.locator('button').first().click();
    await page.locator('.user-chip').waitFor();
    const keys=await page.evaluate(()=>[location.pathname,localStorage.getItem('lab_global_sid'),sessionStorage.getItem('lab_global_sid')]);
    assert.deepEqual(keys,['/account',null,noCookie?'fixture-token':null]);
    await page.reload({waitUntil:'commit'});await page.locator('.user-chip').waitFor();
    await page.getByText('Log out').click();await page.getByText('Log in').waitFor();
    assert.deepEqual(await page.evaluate(()=>[localStorage.getItem('lab_global_sid'),sessionStorage.getItem('lab_global_sid')]),[null,null]);
    assert.deepEqual(problems,[]);
    assert.ok(logs.some(([path,method,,mode])=>path==='/login'&&method==='POST'&&mode===(noCookie?'webview':'cookie')));
    assert.ok(logs.some(([path,method,authenticated])=>path==='/logout'&&method==='POST'&&authenticated));
    console.log(noCookie?'embedded':'normal','login, redirect, reload and logout passed');
    await page.close();
  }
 }finally{await browser.close()}
})().catch(e=>{console.error(e);process.exitCode=1})
