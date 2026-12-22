const assert = require("node:assert/strict");
const {execFileSync} = require("node:child_process");
const {readFile,writeFile} = require("node:fs/promises");
const path = require("node:path");

const [url,output,executablePath,playwrightPath,python] = process.argv.slice(2);
const {chromium} = require(path.resolve(playwrightPath));
const click = (page,css) => page.locator(css).click();
const menu = async (page,css) => { await click(page,"#more-menu"); await click(page,css); };
const count = (page,n) => page.waitForFunction(n => document.querySelector("#in-count")?.textContent === String(n), n);

(async () => {
    const entries = JSON.parse(await readFile(path.join(output,"browser-launches.json"),"utf8"));
    const browser = await chromium.launch({headless:true, executablePath});
    try {
        const desktop = await browser.newContext({ignoreHTTPSErrors:true,viewport:{width:1440,height:900},acceptDownloads:true});
        await desktop.route("https://telegram.org/js/telegram-web-app.js", route => route.fulfill({
            contentType:"text/javascript",body:"window.Telegram={WebApp:{ready(){},initData:" + JSON.stringify(entries.init) + "}};"
        }));
        const page = await desktop.newPage();
        const errors = [];
        page.on("pageerror", error => errors.push(String(error)));
        let preparationItems = 0, sentPrepared = 0, staged = 0;
        page.on("request", request => {
            const route = new URL(request.url()).pathname;
            if (/\/prepare\/[a-f0-9]{32}\/item\//.test(route)) preparationItems++;
            if (/\/publication\/[a-f0-9]{32}\/file\//.test(route)) {
                assert.match(request.headers()["x-7tg-prepared"],/^[a-f0-9]{64}$/);
                sentPrepared++;
            }
            if (route === "/api/publication/stage") staged++;
        });
        await page.goto(url + "/#launch=" + entries.mini);
        await page.locator('.card[aria-label="Fixture 7TV"]').waitFor();
        assert.equal(await page.locator("#draft-title").inputValue(),"Коллекция 7TV");
        await click(page,'.card[aria-label="Fixture 7TV"]');
        await click(page,"#bulk-inclusion");
        await page.locator("#files").setInputFiles([path.resolve("editor/web/demo/leaf.webp"),
            path.resolve("editor/web/demo/wave.webm")]);
        await count(page,2);
        await click(page,"#prepare-zip");
        await page.locator("#publication-consent").check();
        await click(page,"#confirm-publication");
        await page.getByText("Назначьте хотя бы один связанный эмодзи", {exact:false}).waitFor();
        assert.equal(staged,0);
        await click(page,"#stop-publication");
        await menu(page,"#global-labels");
        await page.locator("#bulk-input").fill("👍 ✨");
        await click(page,'#bulk-form button[type="submit"]');
        await menu(page,"#export-from-menu");
        const zip = page.waitForEvent("download");
        await click(page,"#start-export");
        await (await zip).saveAs(path.join(output,"browser-prepared.zip"));
        await click(page,"#cancel-export");
        assert.equal(preparationItems,2);
        await click(page,"#prepare-zip");
        await page.locator("#publication-title").fill("Пробный набор");
        await page.locator("#publication-consent").check();
        await page.screenshot({path:path.join(output,"publication-confirmation.png")});
        const accepted = page.waitForResponse(response => new URL(response.url()).pathname === "/api/publication/stage");
        await click(page,"#confirm-publication");
        const result = await (await accepted).json();
        await page.getByText("Наборы готовы · 2 из 2").waitFor();
        assert.equal(preparationItems,2);
        assert.equal(sentPrepared,2);
        assert.equal(staged,1);
        const href = await page.locator("#published-links a").getAttribute("href");
        assert.match(href,/^https:\/\/t\.me\/addemoji\/e[a-f0-9]{24}_by_fixture_bot$/);
        await page.screenshot({path:path.join(output,"publication-complete.png")});
        await page.reload();
        await count(page,2);
        await menu(page,"#publication-history-button");
        await click(page,'#publication-history button[data-publication="' + result.id + '"]');
        await page.getByText("Наборы готовы · 2 из 2").waitFor();

        const mobile = await browser.newContext({ignoreHTTPSErrors:true,viewport:{width:390,height:844},
            isMobile:true,hasTouch:true});
        await mobile.route("https://telegram.org/js/telegram-web-app.js", route =>
            route.fulfill({contentType:"text/javascript",body:""}));
        const pair = await mobile.newPage();
        pair.on("pageerror", error => errors.push(String(error)));
        await pair.goto(url + "/#enter=" + entries.browser);
        const confirm = pair.getByText("Подтвердить в Telegram",{exact:true});
        await confirm.waitFor();
        await pair.screenshot({path:path.join(output,"browser-pairing-mobile.png")});
        const deepLink = new URL(await confirm.getAttribute("href"));
        const challenge = deepLink.searchParams.get("start").slice(5);
        execFileSync(python,["-m","experiments.emoji-editor.publication_browser_fixture",output,"--approve",challenge]);
        await count(pair,12);
        await menu(pair,"#publication-history-button");
        await pair.getByText("Публикаций пока нет.").waitFor();
        const forbidden = await pair.evaluate(async id => {
            const reply = await fetch("/api/publication/" + id + "/status", {
                method:"POST",headers:{"Content-Type":"application/json","X-7TG-Editor":"1",
                    Authorization:"Bearer " + sessionStorage.getItem("7tg-editor-session")},body:"{}"
            });
            return reply.status;
        },result.id);
        assert.equal(forbidden,404);
        assert.deepEqual(errors,[]);
        const proof = {browser:browser.version(),viewports:[[1440,900],[390,844]],launchSourceRestored:true,
            rejectsMissingLabels:true,zipExported:true,preparedFilesReused:2,ordinaryBrowserApprovedByOwner:true,
            isolation404:true,linksReadBack:true,historyAfterRefresh:true};
        await writeFile(path.join(output,"browser-results.json"),JSON.stringify(proof,null,2)+"\n");
        console.log(JSON.stringify(proof));
    } finally { await browser.close(); }
})().catch(error => { console.error(error); process.exitCode = 1; });
