const assert = require("node:assert/strict");
const {execFileSync} = require("node:child_process");
const {readFile,writeFile} = require("node:fs/promises");
const path = require("node:path");

const [url,output,executablePath,playwrightPath,python] = process.argv.slice(2);
const {chromium} = require(path.resolve(playwrightPath));
const click = (page,css) => page.locator(css).click();
const count = (page,n) => page.waitForFunction(n => document.querySelector("#in-count")?.textContent === String(n), n);
const files = ["leaf.webp","wave.webm","cloud.webp","berry.webp","spark.webm","pop.webm",
    "mellow.webp","music.webm","orbit.webp","peach.webp","puff.webp","wink.webp"].map(x=>path.resolve("editor/web/demo",x));
const shot = async (page,name) => {
    await page.waitForTimeout(300);
    assert(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth &&
        Array.from(document.querySelectorAll("dialog[open],#create:not([hidden]),#selection:not([hidden])"))
            .every(node => node.scrollWidth <= node.clientWidth+1)),name+" overflow");
    await page.screenshot({path:path.join(output,name+".png")});
};
const upload = (page,items) => page.locator("#files").setInputFiles(items);
const status = (page,part) => page.waitForFunction(part=>document.querySelector("#publish-status").textContent.includes(part),part);
async function select(page) {
    await click(page,'.card[aria-label="leaf.webp"]');
    await click(page,"#preview-selected");
    await page.locator("#preview-art img:not([hidden])").waitFor();
    await click(page,'[data-close="preview-dialog"]');
    await page.fill("#search","wave");
    assert.equal(await page.locator(".card").count(),1);
    await click(page,".card");
    await page.fill("#search","");
    await click(page,"#bulk-inclusion");
    await count(page,10);
    await click(page,'[data-scope="excluded"]');
    await click(page,'.card[aria-label="leaf.webp"]');
    await click(page,'.card[aria-label="wave.webm"]');
    await click(page,"#bulk-inclusion");
    await count(page,12);
    await click(page,'[data-scope="included"]');
}
(async () => {
    const entries = JSON.parse(await readFile(path.join(output,"browser-launches.json"),"utf8"));
    const browser = await chromium.launch({headless:true, executablePath});
    let current;
    try {
        const errors = [];
        const make = async (mini,width,height,local=false) => {
            const context = await browser.newContext({ignoreHTTPSErrors:true,viewport:{width,height},
                isMobile:mini,hasTouch:mini});
            await context.route("https://telegram.org/js/telegram-web-app.js",route => route.fulfill({
                contentType:"text/javascript",body:mini ? "window.Telegram={WebApp:{ready(){},initData:" +
                    JSON.stringify(local ? entries.localInit : entries.init) + "}};" : ""}));
            await context.route("https://cdn.7tv.app/**",route=>route.fulfill({path:files[0],contentType:"image/webp"}));
            const page = await context.newPage();
            current = page;
            page.setDefaultTimeout(10000);
            page.on("pageerror", e=>errors.push(e.message));
            page.on("console", m=>{if(m.type()==="error") console.error(m.text().slice(0,140));});
            await page.goto(url+(mini ? "/#launch="+(local ? entries.local : entries.mini) : "/#enter="+entries.browser));
            return page;
        };
        const mini = await make(true,390,844);
        await count(mini,1);
        await shot(mini,"mini-auto-import");
        await click(mini,".card");
        await click(mini,"#bulk-inclusion");
        await count(mini,0);
        await mini.reload();
        await count(mini,1);
        await upload(mini,files);
        await count(mini,1);
        assert.equal(await mini.locator("#sources").isVisible(),false);

        const page = await make(false,1440,900);
        const link = page.locator("#auth-link");
        await page.getByText("Подтвердить в Telegram",{exact:true}).waitFor();
        const challenge = new URL(await link.getAttribute("href")).searchParams.get("start").slice(5);
        execFileSync(python,["-B","-m","experiments.emoji-editor.publication_browser_fixture",output,"--approve",challenge]);
        await page.locator("#set-link").waitFor();
        // Seed an old active draft for this exact account and origin.
        await page.evaluate(async () => {
            const {api} = await import("/media.mjs"), {openStore} = await import("/store.mjs");
            const {newDraft,localItem} = await import("/model.mjs");
            const db = await openStore((await api("auth/session",{})).workspace);
            const d = newDraft("OLD");
            d.items.push(localItem("old.png",{kind:"file"}));
            await db.save(d,null);
        });
        await page.reload();
        await page.locator("#set-link").waitFor();
        await shot(page,"desktop-import");
        assert.equal(await page.evaluate(async ()=>{
            const {api}=await import("/media.mjs"), {openStore}=await import("/store.mjs");
            const db=await openStore((await api("auth/session",{})).workspace);
            return (await db.load(await db.active())).title;
        }),"OLD");
        await page.fill("#set-link","https://7tv.app/emote-sets/01M5SXSSG9QE3YT2P21T4HVJGH");
        await click(page,"#open-set");
        await count(page,1);
        await page.reload();
        await page.locator("#set-link").waitFor();
        await upload(page,path.resolve(output,"incoming.zip"));
        await count(page,4);
        await page.reload();
        await page.locator("#set-link").waitFor();
        await page.locator("#folder").setInputFiles(path.resolve(output,"picked-folder"));
        await count(page,2);
        await page.reload();
        await page.locator("#set-link").waitFor();
        await upload(page,files);
        await count(page,12);
        await click(page,"#create");
        await page.fill("#publication-title","Лесные истории");
        await page.fill("#publication-name","Forest_7");
        await shot(page,"desktop-form");
        await click(page,"#stop-publication");
        assert.equal(await page.locator("#more-menu,.card-info,#draft-title,#publication-consent,#export-dialog").count(),0);
        await select(page);
        await click(page,".card:first-child");
        await shot(page,"desktop-grid");
        await click(page,"#clear-selection");
        await page.setViewportSize({width:320,height:640});
        await click(page,".card:first-child");
        await shot(page,"narrow-grid");
        await click(page,"#clear-selection");
        await page.setViewportSize({width:390,height:844});
        await select(page);
        await shot(page,"mobile-grid");
        await page.reload();
        await page.locator("#set-link").waitFor();
        let starts=0;
        page.on("request",r=>{if(r.url().endsWith("/prepare/start")||r.url().endsWith("/publication/stage")) starts++;});
        const buffer=await readFile(files[0]);
        await upload(page,Array.from({length:201},(_,i)=>({name:i+".webp",mimeType:"image/webp",buffer})));
        await count(page,201);
        assert(await page.locator("#create").isDisabled());
        assert.match(await page.innerText("#limit"),/ещё 1\./);
        await shot(page,"mobile-limit");
        await click(page,".card:first-child");
        await click(page,"#bulk-inclusion");
        await count(page,200);
        assert(await page.locator("#create").isEnabled());
        assert.equal(starts,0);
        await page.reload();
        await page.locator("#set-link").waitFor();
        await upload(page,files.slice(0,3));
        await count(page,3);
        await click(page,"#create");
        await page.fill("#publication-title","Лесные истории");
        for (const bad of ["1a","Cats_","A__b","тест","A".repeat(50)]) {
            await page.fill("#publication-name",bad);
            await click(page,"#confirm-publication");
            await status(page,"Проверьте");
        }
        assert.equal(starts,0);
        await page.fill("#publication-name","Forest_7");
        assert.equal(await page.innerText("#publish-status"),"");
        await shot(page,"mobile-form");
        // Drop the HTTP response after commit. The client must recover the same ID.
        let confirmed=0, job;
        await page.route("**/publication/*/confirm",async route=>{
            const r=await route.fetch();
            job=await r.json();
            confirmed++;
            await route.abort();
        });
        await click(page,"#confirm-publication");
        await status(page,"Задание принято");
        assert.equal(confirmed,1);
        assert.equal(starts,2);
        assert.equal(job.status,"queued");
        await shot(page,"mobile-accepted");
        const session = await page.evaluate(()=>sessionStorage.getItem("7tg-editor-session"));
        await page.close();
        current=mini;
        await mini.waitForTimeout(3500);
        const result = await mini.evaluate(async ({session,id})=>{
            const r=await fetch("/api/publication/"+id+"/status",{method:"POST",headers:{"Content-Type":"application/json",
                "X-7TG-Editor":"1",Authorization:"Bearer "+session},body:"{}"});
            return r.json();
        },{session,id:job.id});
        assert.equal(result.status,"done");
        const forbidden = await mini.evaluate(async id => {
            const {api} = await import("/media.mjs");
            return api("publication/"+id+"/status",{}).then(()=>false,e=>e.message==="not_found");
        },job.id);
        assert(forbidden);
        assert.equal(result.sent,3);
        assert.equal(result.parts[0].url,"https://t.me/addemoji/Forest_7_by_fixture_bot");
        const app = await make(true,390,844,true);
        await app.locator("#set-link").waitFor();
        await shot(app,"mini-import");
        await upload(app,files.slice(0,3));
        await count(app,3);
        await click(app,'.card[aria-label="cloud.webp"]');
        await click(app,"#bulk-inclusion");
        await count(app,2);
        await click(app,"#create");
        let conversions=0;
        app.on("request",r=>{if(r.url().includes("/item/")) conversions++;});
        await app.fill("#publication-title","Два эмодзи");
        await app.fill("#publication-name","forest_7");
        await click(app,"#confirm-publication");
        await status(app,"занято");
        assert.equal(conversions,2);
        await app.fill("#publication-name","Mini_7");
        await click(app,"#confirm-publication");
        await status(app,"@Stickers");
        assert.equal(conversions,2);
        assert.equal(await app.locator("#published-links a").getAttribute("href"),"https://t.me/addemoji/Mini_7_by_fixture_bot");
        await shot(app,"mini-done");
        await app.reload();
        await app.locator("#set-link").waitFor();
        assert.equal(await app.locator("dialog[open],.card").count(),0);
        assert.deepEqual(errors,[]);
        const proof={browser:browser.version(),viewports:[[1440,900],[320,640],[390,844]],mockTelegram:true,
            mock7TV:true,existingDraftPreserved:true,limitBlocked:true,confirmed,closedTabResult:result.status,sent:result.sent,miniNameRetry:true,miniPrepared:conversions,miniSuccess:true};
        await writeFile(path.join(output,"browser-results.json"),JSON.stringify(proof,null,2)+"\n");
        console.log(JSON.stringify(proof));
    } catch(e) {
        if(current && !current.isClosed()) console.log((await current.locator("body").innerText()).slice(0,600));
        throw e;
    } finally { await browser.close(); }
})().catch(error => {console.error(error);process.exitCode=1;});
