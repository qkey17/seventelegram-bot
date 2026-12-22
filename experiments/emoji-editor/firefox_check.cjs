const assert = require("node:assert/strict");
const {spawn} = require("node:child_process");
const {mkdtemp, realpath, rm, writeFile} = require("node:fs/promises");
const path = require("node:path");
const {once} = require("node:events");

const [url, output, executable] = process.argv.slice(2);
const discard = async profile => {
    const root = await realpath(output);
    const target = await realpath(profile);
    assert.ok(target.startsWith(root + path.sep) && path.basename(target).startsWith("firefox-"));
    await rm(target, {recursive:true,force:true,maxRetries:12,retryDelay:150});
};

(async () => {
    const profile = await mkdtemp(path.join(path.resolve(output), "firefox-"));
    await writeFile(path.join(profile,"user.js"),[
        'user_pref("browser.download.folderList", 2);',
        'user_pref("browser.download.dir", ' + JSON.stringify(profile) + ');'
    ].join("\n"));
    const browser = spawn(executable, ["--headless", "--no-remote", "--profile", profile, "--remote-debugging-port", "0", "about:blank"],
        {windowsHide:true, stdio:["ignore","pipe","pipe"]});
    let ws;
    try {
        const listener = await new Promise((resolve, reject) => {
            let result = "";
            const timer = setTimeout(() => reject(new Error("Firefox did not open a BiDi listener")), 10000);
            browser.stderr.on("data", bytes => {
                result += bytes.toString();
                const match = result.match(/WebDriver BiDi listening on (ws:\/\/127\.0\.0\.1:\d+)/);
                if (match) { clearTimeout(timer); resolve(match[1]); }
            });
            browser.once("error", reject);
        });
        ws = new WebSocket(listener + "/session");
        const opened = Promise.withResolvers();
        ws.addEventListener("open", opened.resolve, {once:true});
        ws.addEventListener("error", opened.reject, {once:true});
        await opened.promise;
        let sequence = 0;
        const pending = new Map();
        ws.addEventListener("message", message => {
            const value = JSON.parse(message.data);
            const promise = pending.get(value.id);
            if (!promise) return;
            pending.delete(value.id);
            clearTimeout(promise.timer);
            if (value.type === "success") promise.resolve(value.result);
            else promise.reject(new Error(value.message));
        });
        function query(method, params = {}) {
            const id = ++sequence;
            return new Promise((resolve,reject) => {
                const timer=setTimeout(() => reject(new Error("BiDi timeout: " + method)),10000);
                pending.set(id,{resolve,reject,timer});
                ws.send(JSON.stringify({id,method,params}));
            });
        }
        const session = await query("session.new",{capabilities:{alwaysMatch:{acceptInsecureCerts:false}}});
        const {contexts} = await query("browsingContext.getTree");
        const context = contexts[0].context;
        await query("browsingContext.navigate",{context,url,wait:"complete"});
        const run = async expression => {
            const response=await query("script.evaluate",{expression,target:{context},awaitPromise:true});
            assert.equal(response.type,"success");
            return response.result.value;
        };
        const wait = expression => run(`(async()=>{for(let i=0;i<160;i++){if(${expression})return true;await new Promise(r=>setTimeout(r,50));}return false;})()`);
        const click = selector => run(`document.querySelector(${JSON.stringify(selector)}).click();true`);
        const set = (selector, value, event) => run(`(()=>{const field=document.querySelector(${JSON.stringify(selector)});
            field.value=${JSON.stringify(value)};field.dispatchEvent(new Event(${JSON.stringify(event)},{bubbles:true}));return true;})()`);
        const viewport = (width,height) => query("browsingContext.setViewport",{context,viewport:{width,height},devicePixelRatio:1});
        const screenshot = async filename => {
            const shot = await query("browsingContext.captureScreenshot",{context,origin:"viewport"});
            await writeFile(path.join(output,filename),Buffer.from(shot.data,"base64"));
        };
        const count = (n, e) => wait(`document.querySelector('#in-count').textContent==='${n}' && document.querySelector('#out-count').textContent==='${e}'`);
        const saved = () => wait("document.querySelector('#save-status').dataset.state==='saved'");
        const selector = name => '.card[aria-label*="' + name + '"]';
        await viewport(1440,900);
        assert.equal(await count(12,0),true);
        assert.equal(await wait("document.querySelector('.card img')?.naturalWidth > 0"),true);
        await screenshot("firefox-desktop.png");
        await click(selector("Привет!"));
        await click("#preview-selected");
        assert.equal(await wait("document.querySelector('#preview-art video')?.currentTime > 0"),true);
        await click('[data-close="preview-dialog"]');
        await click("#bulk-inclusion");
        assert.equal(await count(11,1),true);
        assert.equal(await saved(),true);
        await query("browsingContext.reload",{context,wait:"complete"});
        assert.equal(await count(11,1),true);

        await viewport(390,844);
        assert.equal(await run("document.documentElement.scrollWidth===innerWidth"),true);
        await click('[data-scope="excluded"]');
        await click(selector("Привет!"));
        await click("#bulk-inclusion");
        await click('[data-scope="included"]');
        assert.equal(await count(12,0),true);
        await screenshot("firefox-mobile.png");
        await click("#more-menu");
        await click("#global-labels");
        await set("#bulk-input","👍 ✨","input");
        await click('#bulk-form button[type="submit"]');
        assert.equal(await saved(),true);
        assert.equal(await wait("document.querySelector('.card').textContent.includes('👍 ✨')"),true);

        const files = await query("script.evaluate", {expression:"document.querySelector('#files')",target:{context},awaitPromise:false});
        await query("input.setFiles", {context,element:{sharedId:files.result.sharedId},
            files:[path.resolve(output,"fixtures/picked-folder/standalone.png")]});
        assert.equal(await count(1,0),true);
        await click("#prepare-zip");
        await click("#start-export");
        const completed = await wait("document.querySelector('#export-status').textContent.includes('Готово: 1 из 1')");
        assert.equal(completed,true,await run("document.querySelector('#export-status').textContent"));
        await click("#cancel-export");
        await query("browsingContext.reload",{context,wait:"complete"});
        assert.equal(await count(1,0),true);
        await click("#prepare-zip");
        await click("#start-export");
        assert.equal(await wait("document.querySelector('#export-status').textContent.includes('из сохранённых: 1')"),true);
        const evidence={browser:session.capabilities.browserVersion,viewports:[[1440,900],[390,844]],
            demoCards:12,posterLoaded:true,animationPlayed:true,reloadPreservedExclusion:true,
            restoredOnMobile:true,bulkEmojiOnMobile:true,localImportAndZipOnMobile:true,cachedAfterReload:true};
        await writeFile(path.join(output,"firefox-results.json"),JSON.stringify(evidence,null,2)+"\n");
        console.log(JSON.stringify(evidence));
        await query("session.end");
    } finally {
        ws?.close();
        if (browser.exitCode === null && browser.signalCode === null) {
            browser.kill();
            await once(browser,"exit");
        }
        await discard(profile);
    }
})().catch(error=>{console.error(error);process.exitCode=1;});
