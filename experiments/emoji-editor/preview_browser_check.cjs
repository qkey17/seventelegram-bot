const assert = require("node:assert/strict");
const path = require("node:path");
const {writeFile} = require("node:fs/promises");
const [url, output, executablePath, playwright] = process.argv.slice(2);
const {chromium} = require(path.resolve(playwright));
const names=["xdd","ddx","Basedge","MHMM","TrollDespair"];
const card=name=>'.card[aria-label*="'+name+'"]';
const menu=async(page,id)=>{await page.locator("#more-menu").click();await page.locator(id).click();};
const scope=(page,name)=>page.locator('[data-scope="'+name+'"]').click();
const source=async page=>{
    await page.locator("#add-menu").click();
    await page.locator("#from-7tv").click();
    await page.locator("#set-link").fill("https://7tv.app/emote-sets/01M5SXSSG9QE3YT2P21T4HVJGH");
    await page.locator("#open-set").click();
    await page.waitForFunction(()=>document.querySelector("#in-count").textContent==="583");
};
const find=async(page,name)=>{
    await page.locator("#search").fill(name);
    return page.locator(card(name)).first();
};
const image=(node)=>node.locator("img:not([hidden])").first().waitFor();
async function animated(node){
    return node.locator("img:not([hidden])").first().evaluate(async img=>{
        const bytes=await globalThis.previewBlobs.get(img.src).arrayBuffer();
        const {inspectHeader}=await import("/media.mjs");
        return inspectHeader(new Uint8Array(bytes))?.animated;
    });
}

(async()=>{
    const browser=await chromium.launch({headless:true,executablePath});
    try {
        const before=await browser.newContext({viewport:{width:1440,height:900}});
        for(const name of ["app","media"]) await before.route("**/"+name+".mjs",route=>route.fulfill({
            path:path.join(output,"before-"+name+".mjs"),contentType:"text/javascript"
        }));
        const old=await before.newPage();
        let pending;
        old.on("response",r=>{if(r.url().endsWith("/1x_static.webp")&&r.status()===404)pending?.();});
        await old.goto(url);
        await source(old);
        for(const name of names){
            const miss=new Promise(resolve=>{pending=resolve;});
            const target=await find(old,name);
            let timeout;
            try{await Promise.race([miss,new Promise((_,reject)=>{timeout=setTimeout(()=>reject(Error(name)),6000);})]);}
            finally{clearTimeout(timeout);}
            await target.locator(".fallback").waitFor();
            assert.equal(await target.locator("img").count(),0,name);
        }
        await before.close();

        const context=await browser.newContext({viewport:{width:390,height:844},isMobile:true,hasTouch:true});
        await context.addInitScript(()=>{
            const create=URL.createObjectURL, revoke=URL.revokeObjectURL;
            globalThis.previewBlobs=new Map();
            URL.createObjectURL=blob=>{
                const url=create(blob);
                globalThis.previewBlobs.set(url,blob);
                return url;
            };
            URL.revokeObjectURL=url=>{
                globalThis.previewBlobs.delete(url);
                revoke(url);
            };
        });
        const page=await context.newPage();
        const bad=[], prep=[];
        page.on("pageerror",error=>bad.push(String(error)));
        page.on("request",request=>{if(request.url().includes("/api/prepare/"))prep.push(request.url());});
        await page.goto(url);
        await source(page);
        for(const name of names)await image(await find(page,name));
        const remote=await find(page,"SHTO");
        await image(remote);
        assert.equal(await animated(remote),true);
        await menu(page,"#play-toggle");
        await image(remote);
        assert.equal(await animated(remote),false);
        await menu(page,"#play-toggle");
        await image(remote);
        assert.equal(await animated(remote),true);
        const oldUrl=await remote.locator("img:not([hidden])").getAttribute("src");
        await page.locator("#search").fill("");
        await page.evaluate(()=>scrollTo(0,document.body.scrollHeight));
        await page.waitForFunction(()=>scrollY>1000);
        assert.ok(await page.locator(".card").count()<90);
        assert.equal(await page.locator(card("SHTO")).count(),0);
        assert.equal(await page.evaluate(url=>globalThis.previewBlobs.has(url),oldUrl),false);
        await menu(page,"#draft-menu");
        await page.locator("#new-draft").click();
        const fixtures=name=>path.resolve(output,"fixtures",name);
        await page.locator("#files").setInputFiles([fixtures("picked-folder/standalone.png"),fixtures("incoming.zip")]);
        const zipMotion=page.locator(card("unready.gif"));
        await image(zipMotion);
        assert.equal(await animated(zipMotion),true);
        const video=page.locator(card("motion.webm")).locator("video");
        await video.waitFor();
        await page.waitForFunction(()=>document.querySelector(".card video")?.currentTime>0);
        await image(page.locator(card("standalone.png")));
        await menu(page,"#play-toggle");
        await image(zipMotion);
        await image(page.locator(card("motion.webm")));
        assert.equal(await animated(zipMotion),false);
        assert.equal(await video.count(),0);
        await zipMotion.click();
        await page.locator("#bulk-inclusion").click();
        await scope(page,"excluded");
        await image(zipMotion);
        await zipMotion.click();
        await page.locator("#bulk-inclusion").click();
        await scope(page,"included");
        await menu(page,"#play-toggle");
        await image(zipMotion);
        assert.equal(await animated(zipMotion),true);
        await page.screenshot({path:path.join(output,"gallery.png")});
        assert.deepEqual(prep,[]);
        assert.deepEqual(bad,[]);
        const result={browser:browser.version(),baselineEmpty:names,restored:names,remoteAnimation:true,
            localStatic:true,zipGif:true,zipWebm:true,staticFrames:true,restoredExcluded:true,virtualized:true,serverPreparationCalls:0};
        await writeFile(path.join(output,"results.json"),JSON.stringify(result,null,2)+"\n");
        console.log(JSON.stringify(result));
    } finally {await browser.close();}
})().catch(error=>{console.error(error);process.exitCode=1;});
