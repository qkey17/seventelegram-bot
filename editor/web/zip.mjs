const UTF8 = new TextDecoder("utf-8", {fatal: true});
const ENCODE = new TextEncoder();
const DIRECTORY = 0x02014b50;
const LOCAL = 0x04034b50;
const END = 0x06054b50;
export const LIMITS = Object.freeze({entries: 1200, entry: 12 * 1024 ** 2, total: 128 * 1024 ** 2,
    archive: 128 * 1024 ** 2, directory: 2 * 1024 ** 2, ratio: 150, manifest: 2 * 1024 ** 2});
const MEDIA = /\.(?:png|webp|gif|avif|webm)$/iu;

function fail(code) {
    throw new Error(code);
}

async function range(blob, start, size) {
    if (start < 0 || size < 0 || start + size > blob.size) fail("zip_structure");
    return new DataView(await blob.slice(start, start + size).arrayBuffer());
}

function raw(view, start, length) {
    return new Uint8Array(view.buffer, view.byteOffset + start, length);
}
const u16 = (view, offset) => view.getUint16(offset, true);
const u32 = (view, offset) => view.getUint32(offset, true);

function pathKey(name) {
    const clean = name.endsWith("/") ? name.slice(0, -1) : name;
    const parts = clean.split("/");
    if (name.length > 512 || parts.length > 12 ||
        parts.some(part => !part || /^[. ]+$|[. ]$|[\u0000-\u001f\u007f\\:*?"<>|]/u.test(part) ||
            /^(?:con|prn|aux|nul|com[1-9]|lpt[1-9])(?:\.|$)/iu.test(part))) fail("zip_path");
    return clean.normalize("NFC").toLowerCase();
}

function readEnd(tail, start, length) {
    for (let position = tail.byteLength - 22; position >= 0; position--) {
        if (u32(tail, position) !== END || position + 22 + u16(tail, position + 20) !== tail.byteLength) continue;
        const count = u16(tail, position + 10);
        const size = u32(tail, position + 12);
        const directory = u32(tail, position + 16);
        if (u16(tail, position + 4) || u16(tail, position + 6) || u16(tail, position + 8) !== count ||
            directory + size !== start + position || start + position > length) fail("zip_structure");
        return {count, size, directory};
    }
    fail("zip_structure");
}

async function checkLocal(blob, entry, directoryOffset) {
    if (entry.start + 30 > directoryOffset) fail("zip_structure");
    const header = await range(blob, entry.start, 30);
    if (u32(header, 0) !== LOCAL || u16(header, 6) !== entry.flags ||
        u16(header, 8) !== entry.method || u16(header, 26) !== entry.rawName.length) fail("zip_structure");
    const start = entry.start + 30;
    const data = start + entry.rawName.length + u16(header, 28);
    if (data + entry.packed > directoryOffset) fail("zip_structure");
    const localName = raw(await range(blob, start, entry.rawName.length), 0, entry.rawName.length);
    if (!localName.every((byte, index) => byte === entry.rawName[index])) fail("zip_structure");
    let end = data + entry.packed;
    if (entry.flags & 8) {
        const descriptor = await range(blob, end, Math.min(16, directoryOffset - end));
        const marker = descriptor.byteLength >= 16 && u32(descriptor, 0) === 0x08074b50 ? 4 : 0;
        if (descriptor.byteLength < marker + 12 || u32(descriptor, marker) !== entry.crc ||
            u32(descriptor, marker + 4) !== entry.packed || u32(descriptor, marker + 8) !== entry.size) fail("zip_structure");
        end += marker + 12;
    } else if (u32(header, 14) !== entry.crc || u32(header, 18) !== entry.packed || u32(header, 22) !== entry.size) {
        fail("zip_structure");
    }
    return {data, end};
}

export async function indexZip(blob) {
    if (blob.size < 22 || blob.size > LIMITS.archive) fail("zip_size");
    const tailStart = Math.max(0, blob.size - 65557);
    const tail = await range(blob, tailStart, blob.size - tailStart);
    const {count, size, directory} = readEnd(tail, tailStart, blob.size);
    if (count > LIMITS.entries + 100 || size > LIMITS.directory) fail("zip_quota");
    const central = await range(blob, directory, size);
    const entries = [], paths = new Map();
    let offset = 0, total = 0;
    for (let index = 0; index < count; index++) {
        if (offset + 46 > size || u32(central, offset) !== DIRECTORY) fail("zip_structure");
        const flags = u16(central, offset + 8), method = u16(central, offset + 10);
        const packed = u32(central, offset + 20), unpacked = u32(central, offset + 24);
        const nameSize = u16(central, offset + 28), extra = u16(central, offset + 30), comment = u16(central, offset + 32);
        if (offset + 46 + nameSize + extra + comment > size || u16(central, offset + 34)) fail("zip_structure");
        if (flags & ~0x80e || ![0, 8].includes(method) || (method === 0 && packed !== unpacked)) fail("zip_method");
        const rawName = raw(central, offset + 46, nameSize);
        const name = UTF8.decode(rawName);
        const key = pathKey(name);
        const folder = name.endsWith("/");
        const attributes = u32(central, offset + 38);
        const unixType = attributes >>> 28;
        if ((unixType && unixType !== (folder ? 4 : 8)) || (!!(attributes & 16) && !folder) ||
            (folder && unpacked !== 0)) fail("zip_type");
        if (paths.has(key)) fail("zip_collision");
        paths.set(key, folder);
        total += unpacked;
        if (unpacked > LIMITS.entry || total > LIMITS.total || unpacked > LIMITS.ratio * Math.max(1, packed)) fail("zip_quota");
        entries.push({name, key, folder, rawName, start: u32(central, offset + 42),
            crc: u32(central, offset + 16), packed, size: unpacked, method, flags});
        offset += 46 + nameSize + extra + comment;
    }
    if (offset !== size) fail("zip_structure");
    for (const key of paths.keys()) {
        const parts = key.split("/");
        parts.pop();
        while (parts.length) {
            if (paths.get(parts.join("/")) === false) fail("zip_collision");
            parts.pop();
        }
    }
    let end = 0;
    for (const entry of [...entries].sort((a, b) => a.start - b.start)) {
        if (entry.start !== end) fail("zip_structure");
        const location = await checkLocal(blob, entry, directory);
        entry.data = location.data;
        end = location.end;
    }
    if (end !== directory) fail("zip_structure");
    const manifest = entries.find(entry => entry.name === "manifest.json");
    return {entries: entries.filter(entry => !entry.folder && MEDIA.test(entry.name))
        .map(({name, data, size, packed, method, crc}) => ({name, data, size, packed, method, crc})),
        manifest: manifest && manifest.size <= LIMITS.manifest
            ? UTF8.decode(await (await extractZip(blob, manifest)).arrayBuffer()) : null,
        ignored: entries.filter(entry => !entry.folder && !MEDIA.test(entry.name) && entry !== manifest).length};
}

const CRC_TABLE = Array.from({length: 256}, (_, value) => {
    for (let bit = 0; bit < 8; bit++) value = value & 1 ? 0xedb88320 ^ (value >>> 1) : value >>> 1;
    return value >>> 0;
});
export function crc32(bytes, initial = 0) {
    let crc = ~initial;
    for (const byte of bytes) crc = CRC_TABLE[(crc ^ byte) & 255] ^ (crc >>> 8);
    return (~crc) >>> 0;
}

export async function extractZip(blob, entry) {
    if (!entry || !Number.isSafeInteger(entry.data) || !Number.isSafeInteger(entry.packed) ||
        !Number.isSafeInteger(entry.size) || entry.data < 0 || entry.packed < 0 ||
        entry.size < 0 || entry.size > LIMITS.entry || entry.data + entry.packed > blob.size ||
        ![0, 8].includes(entry.method)) fail("zip_structure");
    const source = blob.slice(entry.data, entry.data + entry.packed);
    let stream = source.stream();
    if (entry.method === 8) {
        try {
            stream = stream.pipeThrough(new DecompressionStream("deflate-raw"));
        } catch {
            fail("zip_decoder");
        }
    }
    const reader = stream.getReader(), chunks = [];
    let size = 0, crc = 0;
    try {
        for (;;) {
            const {done, value} = await reader.read();
            if (done) break;
            size += value.length;
            if (size > entry.size) {
                await reader.cancel();
                fail("zip_quota");
            }
            crc = crc32(value, crc);
            chunks.push(value);
        }
    } finally {
        reader.releaseLock();
    }
    if (size !== entry.size || crc !== entry.crc) fail("zip_crc");
    return new Blob(chunks);
}

function block(size, words, sizes) {
    const data = new DataView(new ArrayBuffer(size));
    for (const [offset, value] of words) data.setUint32(offset, value, true);
    for (const [offset, value] of sizes) data.setUint16(offset, value, true);
    return data.buffer;
}

export async function buildZip(files) {
    const body = [], directory = [], names = new Set();
    let position = 0, directorySize = 0;
    if (files.length > LIMITS.entries + 1) fail("zip_quota");
    for (const {name, blob} of files) {
        const path = pathKey(name), label = ENCODE.encode(name);
        if (names.has(path) || position + blob.size > LIMITS.total || blob.size > LIMITS.entry) fail("zip_quota");
        names.add(path);
        const crc = crc32(new Uint8Array(await blob.arrayBuffer()));
        const date = 33; // 1980-01-01, stable across repeated exports.
        const header = block(30, [[0, LOCAL], [14, crc], [18, blob.size], [22, blob.size]],
            [[4, 20], [6, 0x800], [12, date], [26, label.length]]);
        const record = block(46, [[0, DIRECTORY], [16, crc], [20, blob.size], [24, blob.size], [42, position]],
            [[4, 20], [6, 20], [8, 0x800], [14, date], [28, label.length]]);
        body.push(header, label, blob);
        directory.push(record, label);
        position += 30 + label.length + blob.size;
        directorySize += 46 + label.length;
    }
    const end = block(22, [[0, END], [12, directorySize], [16, position]], [[8, files.length], [10, files.length]]);
    return new Blob([...body, ...directory, end], {type: "application/zip"});
}
