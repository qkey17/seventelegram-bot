const assert = require("node:assert/strict");
const {readFile, writeFile} = require("node:fs/promises");
const path = require("node:path");

const [url, output, executablePath, playwrightPath] = process.argv.slice(2);
const {chromium} = require(path.resolve(playwrightPath));
const fixture = name => path.resolve(output, "fixtures", name);
const setId = "01M5SXSSG9QE3YT2P21T4HVJGH";
const emoteId = "01F6PWXW5R0005589X3BDJC4QC";
const selector = name => '.card[aria-label*="' + name + '"]';
const saved = page => page.waitForFunction(() => document.querySelector("#save-status").dataset.state === "saved");
const count = (page, included, excluded) => page.waitForFunction(([a,b]) =>
    document.querySelector("#in-count").textContent === String(a) &&
    document.querySelector("#out-count").textContent === String(b), [included, excluded]);
const more = async (page, action) => {
    await page.locator("#more-menu").click();
    await page.locator(action).click();
};
const archive = async (page, name) => {
    const received = page.waitForEvent("download", {timeout:60_000});
    await page.locator("#prepare-zip").click();
    await page.locator("#start-export").click();
    const file = await received;
    await file.saveAs(path.join(output, name));
    const summary = await page.locator("#export-status").textContent();
    await page.locator("#cancel-export").click();
    return summary;
};

async function live7tv(browser) {
    const context = await browser.newContext({viewport:{width:1440,height:900},acceptDownloads:true});
    try {
        const page = await context.newPage();
        await page.goto(url);
        await count(page,12,0);
        await page.locator("#add-menu").click();
        await page.locator("#from-7tv").click();
        const loaded = page.waitForResponse(response => response.url().endsWith("/api/set"), {timeout:45_000});
        await page.locator("#set-link").fill("https://7tv.app/emote-sets/" + setId);
        await page.locator("#open-set").click();
        const metadata = await (await loaded).json();
        assert.equal(metadata.items.length,metadata.total);
        await count(page,metadata.total,0);
        await more(page,"#select-visible");
        await page.locator("#bulk-inclusion").click();
        await count(page,0,metadata.total);
        await page.locator('[data-scope="excluded"]').click();
        const keys = [...new Set([false,true].map(animated => metadata.items.find(item =>
            item.animated === animated && !item.error && item.variants.length > 0).key))];
        assert.equal(keys.length,2);
        for (const key of keys) {
            const selected = metadata.items.find(item => item.key === key);
            await page.locator("#search").fill(selected.name);
            await page.locator('.card[data-id="7tv:' + setId + ':' + key + '"]').click();
        }
        await page.locator("#bulk-inclusion").click();
        await page.locator('[data-scope="included"]').click();
        await count(page,2,metadata.total - 2);
        await page.locator("#files").setInputFiles(fixture("picked-folder/standalone.png"));
        await count(page,3,metadata.total - 2);
        const submitted = [];
        page.on("request", request => {
            if (request.url().endsWith("/prepare/start")) {
                submitted.push(request.postDataJSON().items.map(entry => entry.key || entry.kind));
            }
        });
        const summary = await archive(page,"7tv-live-sample.zip");
        assert.match(summary,/3 из 3/);
        assert.equal(submitted.length,1);
        assert.deepEqual(new Set(submitted[0]),new Set([...keys,"local"]));
        const proof = {setId,total:metadata.total,version:metadata.version,metadataFingerprint:metadata.fingerprint,
            selectedRemoteKeys:keys,local:1,excluded:metadata.total-2,summary};
        await writeFile(path.join(output,"7tv-live-results.json"),JSON.stringify(proof,null,2)+"\n");
        console.log(JSON.stringify(proof));
    } finally {
        await context.close();
    }
}

(async () => {
    const browser = await chromium.launch({headless:true, executablePath});
    try {
        const desktop = await browser.newContext({viewport:{width:1440,height:900}, acceptDownloads:true});
        const page = await desktop.newPage();
        const errors = [];
        page.on("pageerror", error => errors.push(String(error)));
        await page.goto(url);
        await count(page, 12, 0);
        await page.locator(".card img").first().waitFor();
        await page.screenshot({path:path.join(output,"chromium-desktop.png")});
        assert.equal(await page.locator('link[rel="icon"]').getAttribute("href"), "/logo.svg");
        const logo = await page.request.get(url + "logo.svg");
        assert.match(logo.headers()["content-type"], /svg/);
        await page.locator(selector("Привет!")).click();
        await page.locator("#preview-selected").click();
        await page.waitForFunction(() => document.querySelector("#preview-art video")?.currentTime > 0);
        await page.locator('[data-close="preview-dialog"]').click();
        assert.equal(await page.locator("#preview-art video").count(),0);
        await page.locator("#clear-selection").click();
        await page.locator("#files").setInputFiles(fixture("unsafe.zip"));
        await page.waitForFunction(() => document.querySelector("#notice").textContent.includes("небезопасный путь"));
        for (const [name, message] of [["unsafe-link.zip","ссылка"], ["unsafe-ratio.zip","лимит"]]) {
            await page.locator("#files").setInputFiles(fixture(name));
            await page.waitForFunction(message => document.querySelector("#notice").textContent.includes(message), message);
        }
        await page.locator("#folder").setInputFiles(fixture("picked-folder"));
        await count(page, 2, 0);
        await page.locator("#files").setInputFiles(fixture("incoming.zip"));
        await count(page, 6, 0);
        await page.locator(selector("skip.png")).click();
        await page.locator("#bulk-inclusion").click();
        await count(page, 5, 1);
        await more(page, "#global-labels");
        await page.locator("#bulk-input").fill("👍 ✨");
        await page.locator('#bulk-form button[type="submit"]').click();
        await more(page, "#order-toggle");
        await page.locator(selector("unready.gif")).click();
        await page.locator(selector("standalone.png")).click();
        await page.locator("#finish-order").click();
        await saved(page);
        let submissions = 0;
        let oversizedOrExcluded = false;
        page.on("request", request => {
            if (!/\/item\//.test(request.url())) return;
            submissions++;
            const bytes = request.postDataBuffer();
            if (bytes?.includes(Buffer.from("An excluded entry"))) oversizedOrExcluded = true;
        });
        const first = await archive(page, "chromium-first.zip");
        assert.match(first, /5 из 5.*без перекодирования: 4.*из сохранённых: 0/);
        assert.equal(submissions, 5);
        assert.equal(oversizedOrExcluded, false);
        await page.reload();
        await count(page, 5, 1);
        await page.locator(selector("unready.gif")).click();
        await page.locator("#bulk-labels").click();
        await page.locator("#bulk-input").fill("🔥");
        await page.locator('#bulk-form button[type="submit"]').click();
        await saved(page);
        const cached = await archive(page, "chromium-cache.zip");
        assert.match(cached, /5 из 5.*из сохранённых: 5/);
        assert.equal(submissions, 5);

        await more(page, "#draft-menu");
        await page.locator("#new-draft").click();
        await page.locator("#files").setInputFiles(path.join(output,"chromium-cache.zip"));
        await count(page, 5, 0);
        assert.match(await page.locator(selector("unready.gif")).textContent(), /🔥/);
        await page.locator("#files").setInputFiles({
            name:"damaged.png", mimeType:"image/png", buffer:Buffer.from("damaged fixture")
        });
        await count(page,6,0);
        const partial = await archive(page,"chromium-partial.zip");
        assert.match(partial,/5 из 6/);

        const mobile = await browser.newContext({viewport:{width:390,height:844},deviceScaleFactor:1,
            isMobile:true,hasTouch:true,acceptDownloads:true});
        const small = await mobile.newPage();
        small.on("pageerror", error => errors.push(String(error)));
        const poster = await readFile("editor/web/demo/leaf.webp");
        const cdnCalls = [];
        await small.route("https://cdn.7tv.app/**", route => {
            cdnCalls.push(route.request().url());
            return route.fulfill({body:poster,contentType:"image/webp",headers:{"Access-Control-Allow-Origin":"*"}});
        });
        await small.route("**/api/set", route => route.fulfill({json:{
            setId, name:"Большой контрольный набор", version:"2026-12-20T00:00:00Z",
            fingerprint:"f".repeat(64), total:583, items:Array.from({length:583}, (_, i) => ({
                key:i.toString(16).padStart(32,"0"), emoteId, name:"Эмоут " + String(i+1).padStart(3,"0"),
                animated:i % 2 === 0,error:null,variants:[{name:"4x.webp",format:"webp",size:123,width:128,height:128,frames:3}]
            }))}}));
        await small.goto(url);
        await count(small, 12, 0);
        await small.locator("#add-menu").tap();
        await small.locator("#from-7tv").tap();
        await small.locator("#set-link").fill("https://7tv.app/emote-sets/" + setId);
        await small.locator("#open-set").tap();
        await count(small, 583, 0);
        await small.locator(".card img").first().waitFor();
        const mountedTop = await small.locator(".card").count();
        assert.ok(mountedTop < 90);
        assert.equal(await small.evaluate(() => document.documentElement.scrollWidth === innerWidth),true);
        await small.screenshot({path:path.join(output,"chromium-mobile.png")});
        await small.evaluate(() => scrollTo(0, document.body.scrollHeight));
        await small.locator(selector("Эмоут 583")).waitFor();
        const mountedBottom = await small.locator(".card").count();
        assert.ok(mountedBottom < 90);
        await small.evaluate(() => scrollTo(0,0));
        await small.locator("#search").fill("Эмоут 58");
        await more(small,"#select-visible");
        assert.match(await small.locator("#selection-count").textContent(),/10$/);
        await small.locator("#bulk-inclusion").tap();
        await count(small, 573, 10);
        await saved(small);
        await small.reload();
        await count(small, 573, 10);
        await small.locator('[data-scope="excluded"]').tap();
        await small.locator(selector("Эмоут 583")).tap();
        await small.locator("#bulk-inclusion").tap();
        await count(small, 574, 9);
        assert.ok(cdnCalls.length > 0);
        assert.deepEqual(errors, []);
        const evidence = {browser:browser.version(),first,cached,submissions,excludedNotSubmitted:!oversizedOrExcluded,
            restoredImport:true,animationPlayedAndReleased:true,unsafeImports:3,partial,collection:583,mountedTop,mountedBottom,
            mobileReloadPreservedExclusion:true,touchRecovery:true,viewports:[[1440,900],[390,844]]};
        await writeFile(path.join(output,"chromium-results.json"),JSON.stringify(evidence,null,2) + "\n");
        console.log(JSON.stringify(evidence));
        if (process.env.EDITOR_LIVE_7TV === "1") await live7tv(browser);
    } finally {
        await browser.close();
    }
})().catch(error => { console.error(error); process.exitCode = 1; });
