import {api, itemBlob} from "./media.mjs";

const PHASES = {
    metadata: "Метаданные", queued: "Очередь", downloading: "Загрузка исходника",
    waiting_conversion: "Ожидание ресурсного слота", converting: "Проверка и конвертация",
    idle: "Подготовка элемента", complete: "Чтение результата"
};

function descriptor(item, sets) {
    const source = item.source;
    if (source.kind !== "7tv") return {kind: "local"};
    const set = sets.get(source.setId);
    return {kind: "7tv", setId: source.setId, key: item.id.split(":").at(-1),
        version: source.version, fingerprint: set?.fingerprint};
}

function payload(response) {
    const bytes = Uint8Array.from(atob(response.bytes), text => text.charCodeAt(0));
    if (bytes.length !== response.size || !["png", "webp", "webm"].includes(response.format)) throw new Error("invalid_media");
    return {blob: new Blob([bytes]), format: response.format, sha256: response.sha256, size: response.size,
        unchanged: response.unchanged, truncated: response.truncated, receipt: response.receipt};
}

export async function prepare(draft, store, archive, progress) {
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
    if (!pending.length) return {failures: failures()};
    // One immutable import per document. Only inclusion can change between attempts.
    for (const entry of pending) entry.cached = store.prepared.get(entry.item.id);
    const missing = pending.filter(entry => !entry.cached);
    missing.forEach((entry, index) => { entry.index = index; });
    const state = missing.length ? await api("prepare/start", {items: missing.map(entry => entry.source)}) : null;
    const prefix = state ? "prepare/" + state.token + "/" : "";
    let timer;
    let active = -1;
    try {
        for (const {index, item, position, source: entry, cached: saved} of pending) {
            progress(position, chosen.length, "Подготовка", item.name);
            let data = saved;
            if (!data) {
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
                active = index;
                timer = setInterval(async () => {
                    try {
                        const current = await api(prefix + "status", {});
                        if (active === index) {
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
                store.prepared.set(item.id, data);
            }
            report.set(item.id, {status: "ready"});
            files.push({name: item.name, ...data, emojis: item.emojis});
        }
        return {entries: files, failures: failures()};
    } finally {
        clearInterval(timer);
        if (state) await api(prefix + "finish", {}).catch(() => {});
    }
}
