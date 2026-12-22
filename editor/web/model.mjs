export const DRAFT_SCHEMA = "7tg.emoji-draft";
export const MANIFEST_SCHEMA = "7tg.emoji-manifest";
export const VERSION = 1;
export const MAX_ITEMS = 1200;
export const MAX_DRAFT_BYTES = 192 * 1024 ** 2;
export const MEDIA = /\.(png|webp|gif|avif|webm)$/iu;

export const newDraft = title => ({
    schema: DRAFT_SCHEMA, version: VERSION, id: crypto.randomUUID(), revision: 0,
    title, items: [], sets: [], assets: {}, updatedAt: new Date().toISOString()
});

export function safeName(value, fallback = "Эмоут") {
    return (String(value || "").replace(/[\u0000-\u001f\u007f\u202a-\u202e\u2066-\u2069]/gu, "")
        .normalize("NFC").trim().slice(0, 160) || fallback);
}

export function parseEmojis(input, allowed) {
    const tokens = Array.isArray(input) ? input : [...new Intl.Segmenter(undefined, {granularity: "grapheme"})
        .segment(input.trim().replace(/[\s,;]+/gu, ""))].map(segment => segment.segment);
    if (tokens.length > 20 || tokens.some(token => typeof token !== "string" || !allowed.has(token))) {
        throw new Error("emoji_invalid");
    }
    return [...new Set(tokens)];
}

export function applyLabels(items, ids, values, append, allowed) {
    const labels = parseEmojis(values, allowed);
    const replacements = new Map();
    for (const item of items) {
        if (!ids.has(item.id)) continue;
        replacements.set(item.id, parseEmojis(append ? [...new Set([...item.emojis, ...labels])] : labels, allowed));
    }
    for (const item of items) if (replacements.has(item.id)) item.emojis = replacements.get(item.id);
}

export function moveBefore(items, movingId, targetId) {
    if (movingId === targetId) return;
    const source = items.findIndex(item => item.id === movingId);
    const target = items.findIndex(item => item.id === targetId);
    if (source < 0 || target < 0) return;
    const [item] = items.splice(source, 1);
    items.splice(source < target ? target - 1 : target, 0, item);
}

export function moveToIndex(items, id, index) {
    const source = items.findIndex(item => item.id === id);
    if (source < 0 || !Number.isInteger(index) || index < 0 || index >= items.length || index === source) return false;
    const [item] = items.splice(source, 1);
    items.splice(index, 0, item);
    return true;
}

export function filterItems(items, query, type, scope) {
    const words = query.normalize("NFC").trim().toLocaleLowerCase().split(/\s+/u).filter(Boolean);
    return items.filter(item => {
        if (scope === "included" && !item.included || scope === "excluded" && item.included ||
            type === "animation" && item.kind !== "animation" || type === "static" && item.kind !== "static" ||
            type === "unknown" && item.kind !== "unknown" ||
            type === "local" && !["file", "zip"].includes(item.source.kind) ||
            type === "7tv" && item.source.kind !== "7tv") return false;
        if (!words.length) return true;
        const text = [item.name, item.source.path, ...item.emojis].filter(Boolean).join(" ").toLocaleLowerCase();
        return words.every(word => text.includes(word));
    });
}

export function ensureCapacity(draft, count, bytes) {
    if (draft.items.length + count > MAX_ITEMS ||
        Object.values(draft.assets).reduce((sum, size) => sum + size, 0) + bytes > MAX_DRAFT_BYTES) {
        throw new Error("draft_quota");
    }
}

export function mergeRemote(draft, snapshot) {
    const previous = draft.sets.find(set => set.setId === snapshot.setId);
    const prefix = "7tv:" + snapshot.setId + ":";
    const old = new Map(draft.items.filter(item => item.id.startsWith(prefix)).map(item => [item.id, item]));
    if (snapshot.total !== snapshot.items.length) throw new Error("set_incomplete");
    const active = new Set();
    const incoming = snapshot.items.map(row => {
        const id = prefix + row.key;
        if (active.has(id)) throw new Error("set_incomplete");
        active.add(id);
        return {id, name: safeName(row.name), kind: row.error ? "unknown" : row.animated ? "animation" : "static",
            included: !row.error, emojis: [], state: row.error ? "unavailable" : "pending",
            source: {kind: "7tv", setId: snapshot.setId, version: snapshot.version, emoteId: row.emoteId,
                variants: row.variants, error: row.error || null}};
    });
    const added = incoming.filter(item => !old.has(item.id));
    ensureCapacity(draft, added.length, 0);
    for (const item of incoming) {
        const existing = old.get(item.id);
        if (existing) Object.assign(existing, {source: item.source, name: item.name, kind: item.kind, state: item.state});
    }
    for (const [id, item] of old) {
        if (active.has(id)) continue;
        item.state = "unavailable";
        item.source = {...item.source, error: "not_in_current_set"};
    }
    draft.items.push(...added);
    draft.sets = draft.sets.filter(set => set.setId !== snapshot.setId);
    draft.sets.push({...snapshot, items: undefined});
    return {added: added.length, changed: !!previous && previous.fingerprint !== snapshot.fingerprint};
}

export function localItem(name, source, labels = [], kind = null) {
    const extension = name.match(MEDIA)?.[1]?.toLowerCase();
    return {id: crypto.randomUUID(), name: safeName(name.split("/").at(-1)), source,
        kind: kind || (["gif", "webm"].includes(extension) ? "animation" :
            extension === "png" ? "static" : "unknown"),
        included: true, emojis: labels, state: "unchecked"};
}

function cleanProvenance(source) {
    if (source?.kind === "7tv") {
        const {kind, setId, version, emoteId, variants, error} = source;
        const identifier = /^(?:[0-9a-f]{24}|[0-7][0-9A-HJKMNP-TV-Z]{25})$/iu;
        if (typeof setId !== "string" || !identifier.test(setId) ||
            (emoteId !== null && (typeof emoteId !== "string" || !identifier.test(emoteId)))) return {kind};
        const media = Array.isArray(variants) ? variants.filter(file => file && typeof file.name === "string" &&
            /^[1-4]x\.(?:webp|avif|gif|png)$/u.test(file.name)).slice(0, 4).map(file => ({
                name: file.name, format: file.name.split(".")[1], width: Number(file.width) || 0,
                height: Number(file.height) || 0, frames: Number(file.frames) || 0, size: Number(file.size) || 0
            })) : [];
        return {kind, setId, version: typeof version === "string" ? version.slice(0, 64) : null,
            emoteId, variants: media, error: typeof error === "string" ? error.slice(0, 48) : null};
    }
    return {kind: ["file", "zip", "demo"].includes(source?.kind) ? source.kind : "file"};
}

export function readManifest(raw, allowed) {
    if (!raw) return null;
    let data;
    try { data = JSON.parse(raw); } catch { return null; }
    if (data?.schema !== MANIFEST_SCHEMA) return null;
    if (data.version !== VERSION) throw new Error("manifest_version");
    if (!Array.isArray(data.items) || data.items.length > MAX_ITEMS) throw new Error("manifest_invalid");
    const files = new Map();
    for (const row of data.items) {
        if (!row || typeof row !== "object" || (row.file !== null && typeof row.file !== "string")) throw new Error("manifest_invalid");
        if (!row.file) continue;
        if (files.has(row.file)) throw new Error("manifest_invalid");
        if (!Array.isArray(row.emojis)) throw new Error("manifest_invalid");
        files.set(row.file, {name: safeName(row.name), emojis: parseEmojis(row.emojis, allowed),
            kind: ["static", "animation"].includes(row.kind) ? row.kind : null, provenance: cleanProvenance(row.source)});
    }
    return {title: safeName(data.title, "Набор"), files};
}

export function makeManifest(draft, prepared = new Map()) {
    return {
        schema: MANIFEST_SCHEMA, version: VERSION,
        draft: {id: draft.id, revision: draft.revision}, title: draft.title,
        sets: draft.sets.map(({setId, version, fingerprint, total}) => ({setId, version, fingerprint, total})),
        items: draft.items.map((item, index) => {
            const output = prepared.get(item.id);
            return {id: item.id, position: index + 1, name: item.name, kind: item.kind,
                included: item.included, emojis: item.emojis.slice(),
                source: cleanProvenance(item.provenance || item.source),
                status: !item.included ? "excluded" : output?.status || (item.state === "unavailable" ? "unavailable" : "pending"),
                file: output?.file || null, sha256: output?.hash || null, media: output?.media || null,
                reason: output?.reason || null};
        })
    };
}
