const PREVIEW_LIMIT = 768 * 1024;
const text = (bytes, position, size) => new TextDecoder().decode(bytes.subarray(position, position + size));

export class ArchiveWorker {
    constructor() {
        this.worker = new Worker("/zip-worker.mjs", {type: "module"});
        this.waiting = new Map();
        this.sequence = 0;
        this.worker.onmessage = ({data}) => {
            const pending = this.waiting.get(data.id);
            if (!pending) return;
            this.waiting.delete(data.id);
            if (data.error) pending.reject(new Error(data.error));
            else pending.resolve(data.value);
        };
        this.worker.onerror = () => {
            for (const pending of this.waiting.values()) pending.reject(new Error("worker_unavailable"));
            this.waiting.clear();
        };
    }

    run(op, args) {
        const id = ++this.sequence;
        return new Promise((resolve, reject) => {
            this.waiting.set(id, {resolve, reject});
            this.worker.postMessage({id, op, ...args});
        });
    }
}

let bearer;
export function setSession(session) { bearer = session; }

export async function api(path, body, signal, receipt) {
    const binary = body instanceof Blob;
    const headers = {"X-7TG-Editor": "1", "Content-Type": binary ? "application/octet-stream" : "application/json"};
    if (bearer) headers.Authorization = "Bearer " + bearer;
    if (receipt) headers["X-7TG-Prepared"] = receipt;
    const response = await fetch("/api/" + path, {
        method: "POST", credentials: "omit", signal, headers,
        body: binary ? body : JSON.stringify(body)
    });
    const data = await response.json();
    if (!response.ok) throw new Error(data.error || "network");
    return data;
}

export async function loadLimited(url, signal, limit, remote) {
    const response = await fetch(url, {signal, credentials: remote ? "omit" : "same-origin",
        referrerPolicy: "no-referrer", redirect: "error"});
    if (!response.ok || Number(response.headers.get("Content-Length")) > limit || !response.body) {
        if (response.body) await response.body.cancel();
        throw new Error("preview_unavailable");
    }
    const chunks = [], reader = response.body.getReader();
    let size = 0;
    try {
        while (true) {
            const {done, value} = await reader.read();
            if (done) break;
            size += value.length;
            if (size > limit) {
                await reader.cancel();
                throw new Error("preview_unavailable");
            }
            chunks.push(value);
        }
    } finally {
        reader.releaseLock();
    }
    return new Blob(chunks);
}

export async function itemBlob(item, store, archive, signal) {
    const {source} = item;
    signal?.throwIfAborted();
    if (source.kind === "demo") return loadLimited("/demo/" + source.file, signal, PREVIEW_LIMIT, false);
    if (!["file", "zip"].includes(source.kind)) return null;
    const blob = await store.asset(source.asset);
    signal?.throwIfAborted();
    if (!blob) throw new Error("asset_missing");
    return source.kind === "zip" ? archive.run("read", {blob, entry: source.entry}) : blob;
}

function webp(bytes, view) {
    const id = text(bytes, 12, 4);
    if (id === "VP8X" && bytes.length >= 30) {
        const width = 1 + bytes[24] + (bytes[25] << 8) + (bytes[26] << 16);
        const height = 1 + bytes[27] + (bytes[28] << 8) + (bytes[29] << 16);
        return {mime: "image/webp", width, height, animated: !!(bytes[20] & 2)};
    }
    if (id === "VP8L" && bytes[20] === 47 && bytes.length >= 25) {
        const bits = view.getUint32(21, true);
        return {mime: "image/webp", width: (bits & 16383) + 1, height: ((bits >>> 14) & 16383) + 1, animated: false};
    }
    if (id === "VP8 " && bytes.length >= 30 && bytes[23] === 157 && bytes[24] === 1 && bytes[25] === 42) {
        return {mime: "image/webp", width: view.getUint16(26, true) & 16383,
            height: view.getUint16(28, true) & 16383, animated: false};
    }
    return null;
}

export function inspectHeader(bytes) {
    const view = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength);
    if (bytes.length >= 30 && text(bytes, 0, 4) === "RIFF" && text(bytes, 8, 4) === "WEBP") return webp(bytes, view);
    if (bytes.length >= 24 && bytes[0] === 137 && text(bytes, 1, 3) === "PNG" &&
        view.getUint32(4) === 0x0d0a1a0a && text(bytes, 12, 4) === "IHDR") {
        let offset = 8, animated = false;
        while (offset + 8 <= bytes.length) {
            const tag = text(bytes, offset + 4, 4);
            if (tag === "IDAT") break;
            if (tag === "acTL") { animated = true; break; }
            offset += view.getUint32(offset) + 12;
        }
        return {mime: "image/png", width: view.getUint32(16), height: view.getUint32(20), animated};
    }
    if (bytes.length >= 13 && ["GIF87a", "GIF89a"].includes(text(bytes, 0, 6))) {
        return {mime: "image/gif", width: view.getUint16(6, true), height: view.getUint16(8, true), animated: true};
    }
    if (bytes.length >= 16 && text(bytes, 4, 4) === "ftyp" && /^(avif|avis)$/u.test(text(bytes, 8, 4))) {
        const brand = text(bytes, 8, 4);
        return {mime: "image/avif", animated: brand === "avis"};
    }
    if (bytes.length >= 4 && view.getUint32(0) === 0x1a45dfa3) return {mime: "video/webm", animated: true};
    return null;
}

export async function fileKind(blob) {
    const result = inspectHeader(new Uint8Array(await blob.slice(0, 8192).arrayBuffer()));
    return result ? result.animated ? "animation" : "static" : "unknown";
}

async function frame(blob, video, signal) {
    let bitmap;
    const node = video ? document.createElement("video") : null;
    const url = node ? URL.createObjectURL(blob) : null;
    try {
        if (node) {
            node.muted = true;
            node.playsInline = true;
            signal.throwIfAborted();
            await new Promise((resolve, reject) => {
                node.addEventListener("loadeddata", resolve, {once:true, signal});
                node.addEventListener("error", reject, {once:true, signal});
                signal.addEventListener("abort", () => reject(signal.reason), {once:true});
                node.src = url;
            });
        } else bitmap = await createImageBitmap(blob);
        signal.throwIfAborted();
        const width = node ? node.videoWidth : bitmap.width;
        const height = node ? node.videoHeight : bitmap.height;
        if (!width || !height || width * height > 512 ** 2) return null;
        const canvas = document.createElement("canvas");
        canvas.width = width;
        canvas.height = height;
        canvas.getContext("2d").drawImage(node || bitmap, 0, 0);
        return await new Promise(resolve => canvas.toBlob(resolve));
    } finally {
        bitmap?.close();
        if (node) {
            node.removeAttribute("src");
            node.load();
            URL.revokeObjectURL(url);
        }
    }
}

async function display(blob, mode, signal) {
    signal.throwIfAborted();
    const info = inspectHeader(new Uint8Array(await blob.slice(0, 8192).arrayBuffer()));
    if (!info || (info.width !== undefined &&
        (!info.width || !info.height || info.width * info.height > 512 ** 2))) return null;
    const video = info.mime === "video/webm";
    const typed = blob.slice(0, blob.size, info.mime);
    if (mode === "poster" && info.animated) {
        const still = await frame(typed, video, signal);
        return still && {blob: still, video: false};
    }
    return {blob:typed, video};
}

export async function preview(item, mode, store, archive, signal) {
    const source = item.source;
    if (source.kind === "7tv") {
        if (source.error || !/^(?:[A-Fa-f0-9]{24}|[0-7][0-9A-HJKMNP-TV-Z]{25})$/u.test(source.emoteId)) return null;
        const host = "https://cdn.7tv.app/emote/" + source.emoteId + "/";
        const motion = item.kind === "animation";
        const names = !motion ? ["1x.webp", "1x_static.webp", "1x.avif", "1x.png"] :
            mode === "poster" ? ["1x_static.webp", "1x.webp", "1x.gif", "1x.avif"] :
                ["1x.webp", "1x.gif", "1x.avif", "1x_static.webp"];
        for (const name of names) {
            try {
                const blob = await loadLimited(host + name, signal, PREVIEW_LIMIT, true);
                const result = await display(blob, mode, signal);
                if (result && !result.video) return result;
            } catch (error) {
                if (signal.aborted) throw error;
            }
        }
        return null;
    }
    if (source.kind === "demo" && mode === "poster" && source.poster) {
        const stored = await loadLimited("/demo/" + source.poster, signal, PREVIEW_LIMIT, false);
        return {blob: stored.slice(0, stored.size, "image/webp"), video: false};
    }
    if ((source.size ?? 0) > PREVIEW_LIMIT) return null;
    const media = await itemBlob(item, store, archive, signal);
    if (!media || media.size > PREVIEW_LIMIT) return null;
    return display(media, mode, signal);
}

export class PreviewQueue {
    constructor(limit = 4) {
        this.limit = limit;
        this.active = 0;
        this.jobs = [];
    }

    schedule(signal, job) {
        return new Promise((resolve, reject) => {
            this.jobs.push({signal, job, resolve, reject});
            this.next();
        });
    }

    next() {
        while (this.active < this.limit && this.jobs.length) {
            const task = this.jobs.shift();
            if (task.signal.aborted) {
                task.reject(task.signal.reason);
                continue;
            }
            this.active++;
            Promise.resolve().then(task.job).then(task.resolve, task.reject).finally(() => {
                this.active--;
                this.next();
            });
        }
    }
}
