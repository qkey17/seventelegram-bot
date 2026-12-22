import {api, itemBlob} from "./media.mjs";
import {makeManifest, MEDIA} from "./model.mjs";

const PHASES = {
    metadata: "Метаданные", queued: "Очередь", downloading: "Загрузка исходника",
    waiting_conversion: "Ожидание ресурсного слота", converting: "Проверка и конвертация",
    idle: "Подготовка элемента", complete: "Чтение результата"
};

export function jsonBlob(value) {
    return new Blob([JSON.stringify(value, null, 2) + "\n"], {type: "application/json"});
}

export function filename(value, fallback = "7tg-emoji") {
    return value.normalize("NFKD").replace(/[^A-Za-z0-9_-]+/gu, "-").replace(/^-+|-+$/gu, "").slice(0, 55) || fallback;
}

export function download(blob, name) {
    const url = URL.createObjectURL(blob);
    const link = document.createElement("a");
    link.href = url;
    link.download = name;
    document.body.append(link);
    link.click();
    link.remove();
    setTimeout(() => URL.revokeObjectURL(url), 60000);
}

function descriptor(item, sets) {
    const source = item.source;
    if (source.kind !== "7tv") return {kind: "local"};
    const set = sets.get(source.setId);
    return {kind: "7tv", setId: source.setId, key: item.id.split(":").at(-1),
        version: source.version, fingerprint: set?.fingerprint};
}

function identity(item, recipe, plan) {
    const source = item.source;
    return JSON.stringify([recipe, plan, source.asset, source.file, source.entry?.crc, source.entry?.data]);
}

function cachedInput(cached, item, entry) {
    if (!(cached?.value?.blob instanceof Blob)) return null;
    try {
        const [recipe] = JSON.parse(cached.key);
        return cached.key === identity(item, recipe, entry) ? cached.value : null;
    } catch {
        return null;
    }
}

function payload(response) {
    const bytes = Uint8Array.from(atob(response.bytes), text => text.charCodeAt(0));
    if (bytes.length !== response.size || !["png", "webp", "webm"].includes(response.format)) throw new Error("invalid_media");
    return {blob: new Blob([bytes]), format: response.format, sha256: response.sha256, size: response.size,
        unchanged: response.unchanged, truncated: response.truncated, receipt: response.receipt};
}

export function cancelPreparation(run) {
    run.cancelled = true;
    if (run.token) {
        run.cancelling = api("prepare/" + run.token + "/cancel", {}).catch(() => {});
    }
}

export async function prepare(draft, store, archive, control, progress, {buildZip = true} = {}) {
    const chosen = draft.items.filter(item => item.included);
    const sets = new Map(draft.sets.map(set => [set.setId, set]));
    const report = new Map(), files = [];
    const pending = [];
    for (const [index, item] of chosen.entries()) {
        if (item.state === "unavailable") {
            report.set(item.id, {status: "unavailable", reason: item.source.error || "asset_missing"});
        } else pending.push({item, position: index + 1, source: descriptor(item, sets)});
    }
    const failures = () => chosen.filter(item => report.get(item.id)?.status !== "ready")
        .map(item => ({name: item.name, reason: report.get(item.id)?.reason || "invalid_media"}));
    let prepared = 0, cached = 0, unchanged = 0, cacheFailed = false;
    if (!pending.length) return {prepared, cached, unchanged, failures: failures(), cacheFailed, total: chosen.length};

    const getSlot = item => draft.id + ":" + item.id;
    if (!buildZip) {
        for (const entry of pending) {
            if (control.cancelled) throw new Error("cancelled");
            entry.cached = cachedInput(await store.prepared(getSlot(entry.item)).catch(() => null), entry.item, entry.source);
        }
    }
    const missing = pending.filter(entry => !entry.cached);
    missing.forEach((entry, index) => { entry.index = index; });
    const state = missing.length ? await api("prepare/start", {items: missing.map(entry => entry.source)}) : null;
    control.token = state?.token;
    const prefix = state ? "prepare/" + state.token + "/" : "";
    let timer;
    let active = -1;
    try {
        for (const {index, item, position, source: entry, cached: saved} of pending) {
            if (control.cancelled) throw new Error("cancelled");
            progress(position, chosen.length, "Подготовка", item.name);
            const slot = getSlot(item);
            const key = state ? identity(item, state.recipe, entry) : null;
            const stored = key && !saved ? await store.prepared(slot).catch(() => null) : null;
            let data = saved || (stored?.key === key && stored?.value?.blob instanceof Blob ? stored.value : null);
            if (data) {
                cached++;
            } else {
                let source;
                if (entry.kind === "local") {
                    try {
                        source = await itemBlob(item, store, archive);
                        if (!source?.size) throw new Error("asset_missing");
                    } catch (error) {
                        const reason = ["asset_missing", "zip_crc", "zip_quota", "zip_decoder"].includes(error.message)
                            ? error.message : "invalid_media";
                        report.set(item.id, {status: "unavailable", reason});
                        continue;
                    }
                }
                if (control.cancelled) throw new Error("cancelled");
                active = index;
                timer = setInterval(async () => {
                    try {
                        const current = await api(prefix + "status", {});
                        if (active === index && !control.cancelled) {
                            progress(position, chosen.length, PHASES[current.phase] || PHASES.idle, item.name);
                        }
                    } catch { /* status is advisory; the item response carries its outcome */ }
                }, 560);
                let result;
                try {
                    result = await api(prefix + "item/" + index, source || {});
                } catch (error) {
                    if (["busy", "expired", "cancelled", "plan"].includes(error.message)) throw error;
                    report.set(item.id, {status: "unavailable", reason: "network"});
                    continue;
                } finally {
                    active = -1;
                    clearInterval(timer);
                }
                if (!result.ready) {
                    report.set(item.id, {status: "needs_conversion", reason: result.reason || "invalid_media"});
                    if (result.reason === "resource_unavailable") throw new Error(result.reason);
                    continue;
                }
                data = payload(result);
                await store.remember(slot, {key, value: data}).catch(() => { cacheFailed = true; });
                prepared++;
            }
            if (control.cancelled) throw new Error("cancelled");
            unchanged += Number(data.unchanged);
            const name = filename(item.name.replace(MEDIA, ""), "emoji");
            const file = String(position).padStart(4, "0") + "-" + name + "." + data.format;
            report.set(item.id, {status: "ready", file, hash: data.sha256,
                media: {format: data.format, bytes: data.size, unchanged: data.unchanged, truncated: data.truncated}});
            files.push(buildZip ? {name: file, blob: data.blob} : {name: item.name, ...data, emojis: item.emojis});
        }
        if (control.cancelled) throw new Error("cancelled");
        const count = files.length;
        let zip;
        let entries;
        if (buildZip && count) {
            files.push({name: "manifest.json", blob: jsonBlob(makeManifest(draft, report))});
            zip = await archive.run("build", {files});
        }
        if (control.cancelled) throw new Error("cancelled");
        return {zip, entries: buildZip ? undefined : files, count, cached, unchanged, prepared,
            failures: failures(), cacheFailed, total: chosen.length};
    } finally {
        clearInterval(timer);
        if (control.cancelled && !control.cancelling) cancelPreparation(control);
        await control.cancelling;
        if (state) await api(prefix + "finish", {}).catch(() => {});
    }
}
