import {ensureCapacity, filterItems, localItem, MEDIA, mergeRemote, newDraft, readManifest, safeName} from "./model.mjs";
import {ArchiveWorker, api, fileKind, itemBlob, preview, PreviewQueue} from "./media.mjs";
import {prepare} from "./prepare.mjs";
import {authorize} from "./account.mjs";
import {setupPublication} from "./publish.mjs";

const $ = id => document.getElementById(id);
const text = (node, value) => { node.textContent = value; };
function element(tag, className, value) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (value !== undefined) text(node, value);
    return node;
}
const ERRORS = {
    invalid_link: "Нужна прямая ссылка на набор 7TV.", not_found: "Набор или исходник не найден.",
    set_changed: "Набор 7TV изменился. Откройте ссылку заново.",
    set_too_large: "За один раз можно открыть до 1 200 элементов.",
    set_incomplete: "Не удалось получить целую версию набора.", deadline: "Истекло время ожидания.",
    busy: "Редактор занят. Попробуйте снова через несколько секунд.", expired: "Подготовка больше недоступна. Запустите её снова.",
    draft_quota: "Лимит импорта: 1 200 элементов и 192 МиБ локальных данных.",
    emoji_invalid: "Ошибка списка эмодзи.",
    manifest_invalid: "Манифест ZIP не соответствует содержимому.", manifest_version: "Версия манифеста пока не поддерживается.",
    zip_structure: "Неподдерживаемая или повреждённая структура ZIP.", zip_crc: "Не совпала контрольная сумма записи ZIP.",
    zip_collision: "В архиве есть совпадающие пути или имена.", zip_method: "Метод сжатия или шифрование ZIP не поддерживается.",
    zip_size: "ZIP пуст, повреждён или превышает 128 МиБ.", zip_quota: "Архив превышает лимит размера, числа записей или сжатия.",
    zip_type: "В ZIP обнаружена ссылка или нестандартная запись.", zip_path: "В ZIP обнаружен небезопасный путь.",
    zip_decoder: "Этот браузер не распаковывает Deflate ZIP. Попробуйте выбрать обычные файлы.",
    no_media: "Не найдено поддерживаемых файлов PNG, WebP, GIF, AVIF или WebM.",
    resource_unavailable: "Общий слот v2 недоступен.", timeout: "Истёк дедлайн конвертации.",
    invalid_media: "Медиа повреждено или формат не поддерживается.", invalid_input: "Не удалось подготовить этот формат.",
    decode_failed: "Не удалось декодировать исходник.", asset_missing: "Локальный файл недоступен.",
    cancelled: "Подготовка остановлена.", size: "Исходный файл превышает лимит.",
    network: "Не удалось выполнить операцию. Проверьте соединение и повторите попытку."
};
const board = $("board"), archive = new ArchiveWorker(), previews = new PreviewQueue();
// Files and prepared media live only as long as this document.
const originals = new Map();
const store = {
    asset: async id => originals.get(id),
    prepared: new Map()
};
let draft = newDraft(""), allowed = new Set(), busy = false, publishing;
let scope = "included", filtered = [], dialogItem = null, noticeTimer, frame = null;
const marked = new Set(), mounted = new Map(), mediaJobs = new WeakMap();

function notify(message) {
    text($("notice"), message);
    $("notice").hidden = false;
    clearTimeout(noticeTimer);
    noticeTimer = setTimeout(() => { $("notice").hidden = true; }, 5000);
}

function errorMessage(error) {
    return ERRORS[error?.message] || ERRORS.network;
}

function change(update, {assets = [], reset = false} = {}) {
    const next = structuredClone(draft);
    update(next);
    next.revision++;
    draft = next;
    for (const [id, file] of assets) originals.set(id, file);
    refresh(reset);
}

function locked(value) {
    busy = value;
    for (const id of ["open-set", "choose-files", "choose-folder", "set-link"]) {
        $(id).disabled = value;
    }
    refresh();
}

function refresh(reset = false) {
    const loaded = draft.items.length > 0;
    const included = draft.items.filter(item => item.included).length;
    $("sources").hidden = loaded;
    $("toolbar").hidden = !loaded;
    $("create").hidden = !loaded || !publishing;
    $("create").disabled = busy || included === 0 || included > 200;
    const excess = included - 200;
    $("limit").hidden = excess <= 0;
    text($("limit"), excess > 0 ? "В Telegram можно добавить до 200 эмодзи. Нужно исключить ещё " + excess + "." : "");
    text($("import-status"), busy ? "Открываем эмоуты…" : "");
    text($("in-count"), included);
    text($("out-count"), draft.items.length - included);
    for (const button of document.querySelectorAll("[data-scope]")) {
        button.setAttribute("aria-pressed", String(button.dataset.scope === scope));
    }
    filtered = filterItems(draft.items, $("search").value, "all", scope);
    $("empty").hidden = !loaded || filtered.length > 0;
    text($("empty"), $("search").value.trim() ? "Ничего не найдено" :
        scope === "included" ? "Верните эмоуты из вкладки «Исключены»" : "Нет исключённых эмоутов");
    $("selection").hidden = !marked.size;
    text($("selection-count"), "Выбрано: " + marked.size);
    $("preview-selected").hidden = marked.size !== 1;
    text($("bulk-inclusion"), scope === "included" ? "Исключить" : "Восстановить");
    if (reset && window.scrollY > board.offsetTop) window.scrollTo(0, 0);
    renderGrid();
}

function clearMedia(host) {
    const previous = mediaJobs.get(host);
    if (!previous) return;
    previous.controller.abort();
    const video = host.querySelector("video");
    if (video) {
        video.pause();
        video.removeAttribute("src");
        video.load();
    }
    if (previous.url) URL.revokeObjectURL(previous.url);
    mediaJobs.delete(host);
}

function showMedia(host, item, mode) {
    const key = JSON.stringify([item.id, mode, item.source.asset, item.source.error, item.source.version,
        item.included, item.emojis[0]]);
    if (mediaJobs.get(host)?.key === key) return;
    clearMedia(host);
    const placeholder = element("span", "fallback", item.emojis[0] || "✧");
    host.replaceChildren(placeholder);
    const work = {key, controller: new AbortController(), url: null};
    mediaJobs.set(host, work);
    if (!mode) return;
    const signal = work.controller.signal;
    previews.schedule(signal, async () => {
        const timeout = setTimeout(() => work.controller.abort(), 8000);
        try { return await preview(item, mode, store, archive, signal); }
        finally { clearTimeout(timeout); }
    }).then(result => {
        if (!result || signal.aborted || !host.isConnected) return;
        const node = element(result.video ? "video" : "img");
        node.hidden = true;
        if (result.video) {
            node.muted = true;
            node.loop = mode === "play";
            node.playsInline = true;
            node.autoplay = mode === "play";
        } else {
            node.alt = "";
            node.decoding = "async";
        }
        node.addEventListener(result.video ? "loadeddata" : "load", () => {
            if (!signal.aborted) { node.hidden = false; placeholder.hidden = true; }
        }, {once: true});
        work.url = URL.createObjectURL(result.blob);
        node.src = work.url;
        host.append(node);
    }).catch(() => {});
}

function paintCardMedia(record) {
    const {item, host, visible} = record;
    const mode = item.kind === "static" ? "poster" : "play";
    showMedia(host, item, visible && !document.hidden ? mode : null);
}

const visibleCards = new IntersectionObserver(entries => {
    for (const entry of entries) {
        const record = mounted.get(entry.target.dataset.id);
        if (record?.card !== entry.target) continue;
        record.visible = entry.isIntersecting;
        paintCardMedia(record);
    }
});

function makeCard(item) {
    const card = element("button", "card"), host = element("span", "art");
    card.type = "button";
    card.append(host);
    card.dataset.id = item.id;
    card.addEventListener("click", () => {
        if (marked.has(item.id)) marked.delete(item.id);
        else marked.add(item.id);
        refresh();
    });
    return {card, host, item, visible: false};
}

function renderGrid() {
    const available = Math.max(board.clientWidth, 90);
    const narrow = matchMedia("(max-width:520px)").matches;
    const gap = narrow ? 8 : 10, row = narrow ? 102 : 124;
    const columns = Math.max(1, Math.floor((available + gap) / (available < 850 ? 116 : 140)));
    const width = (available - (columns - 1) * gap) / columns;
    board.style.height = Math.ceil(filtered.length / columns) * row + "px";
    const top = board.getBoundingClientRect().top;
    const first = Math.max(0, (Math.floor(-top / row) - 1) * columns);
    const last = Math.max(first, Math.min(filtered.length, (Math.ceil((innerHeight - top) / row) + 1) * columns));
    const needed = new Set(filtered.slice(first, last).map(item => item.id));
    for (const [id, record] of mounted) {
        if (needed.has(id)) continue;
        visibleCards.unobserve(record.card);
        clearMedia(record.host);
        record.card.remove();
        mounted.delete(id);
    }
    for (let index = first; index < last; index++) {
        const item = filtered[index];
        let record = mounted.get(item.id);
        if (!record) {
            record = makeCard(item);
            mounted.set(item.id, record);
            board.append(record.card);
            visibleCards.observe(record.card);
        }
        const {card} = record;
        record.item = item;
        const adjacent = board.children[index - first];
        if (adjacent !== card) board.insertBefore(card, adjacent || null);
        card.style.width = width + "px";
        card.style.height = row - gap + "px";
        card.style.transform = "translate(" + (index % columns) * (width + gap) + "px," + Math.floor(index / columns) * row + "px)";
        card.setAttribute("aria-pressed", String(marked.has(item.id)));
        card.setAttribute("aria-label", item.name);
        paintCardMedia(record);
    }
}

function scheduleGrid() {
    if (frame !== null) return;
    frame = requestAnimationFrame(() => { frame = null; if (draft) renderGrid(); });
}

async function addSet(event, source) {
    event?.preventDefault();
    if (busy || draft.items.length) return;
    locked(true);
    try {
        const snapshot = await api("set", {link: source || $("set-link").value});
        if (!snapshot.items.length) throw new Error("no_media");
        change(next => mergeRemote(next, snapshot), {reset: true});
    } catch (error) { notify(errorMessage(error)); }
    finally { locked(false); refresh(); }
}

async function importFiles(input) {
    if (busy || draft.items.length || !input.length) return;
    if (input.length > 1 && input.some(file => /\.zip$/iu.test(file.name))) {
        notify("Выберите один ZIP отдельно от других файлов.");
        return;
    }
    if (input.length > 1200) { notify(ERRORS.draft_quota); return; }
    locked(true);
    try {
        const assets = [], items = [];
        let ignored = 0, bytes = 0;
        for (const file of input) {
            const asset = crypto.randomUUID();
            const name = file.webkitRelativePath || file.name;
            if (file.size <= 0 || !(/\.zip$/iu.test(name) || MEDIA.test(name))) { ignored++; continue; }
            if (!/\.zip$/iu.test(name) && file.size > 12 * 1024 ** 2) { ignored++; continue; }
            bytes += file.size;
            ensureCapacity(draft, items.length, bytes);
            if (name.toLowerCase().endsWith(".zip")) {
                const indexed = await archive.run("index", {blob: file});
                const manifest = readManifest(indexed.manifest, allowed);
                ignored += indexed.ignored;
                const remaining = new Map(indexed.entries.map(entry => [entry.name, entry]));
                ensureCapacity(draft, items.length + remaining.size, bytes);
                if (!remaining.size) { bytes -= file.size; continue; }
                const append = (entry, metadata = null) => {
                    const item = localItem(entry.name, {kind: "zip", asset, size: entry.size, path: entry.name, entry},
                        metadata?.emojis, metadata?.kind);
                    if (metadata) {
                        item.name = metadata.name;
                        item.provenance = metadata.provenance;
                    }
                    items.push(item);
                    remaining.delete(entry.name);
                };
                if (manifest) {
                    for (const [path, metadata] of manifest.files) {
                        if (!remaining.has(path)) throw new Error("manifest_invalid");
                        append(remaining.get(path), metadata);
                    }
                }
                for (const entry of remaining.values()) append(entry);
            } else {
                ensureCapacity(draft, items.length + 1, bytes);
                items.push(localItem(name, {kind: "file", asset, size: file.size, path: safeName(name)}, [], await fileKind(file)));
            }
            assets.push([asset, file]);
        }
        if (!items.length) throw new Error("no_media");
        change(next => {
            next.items = items;
            for (const [id, file] of assets) next.assets[id] = file.size;
        }, {assets, reset: true});
        if (ignored) notify("Пропущено файлов: " + ignored);
    } catch (error) { notify(errorMessage(error)); }
    finally { locked(false); refresh(); }
}


function selected() { return draft.items.filter(item => marked.has(item.id)); }

function playPreview() {
    const [item] = selected();
    if (!item) return;
    dialogItem = item;
    text($("preview-name"), item.name);
    $("preview-dialog").showModal();
    showMedia($("preview-art"), item, "play");
}

function configure() {
    window.addEventListener("scroll", scheduleGrid, {passive: true});
    window.addEventListener("resize", scheduleGrid);
    new ResizeObserver(scheduleGrid).observe(board);
    document.addEventListener("visibilitychange", () => {
        if (document.hidden) {
            clearMedia($("preview-art"));
            $("preview-art").replaceChildren();
        } else if (dialogItem && $("preview-dialog").open) showMedia($("preview-art"), dialogItem, "play");
        refresh();
    });
    const mini = globalThis.Telegram?.WebApp;
    if (mini?.initData) {
        mini.ready?.();
        mini.onEvent?.("deactivated", () => $("preview-dialog").close());
    }
    $("set-form").onsubmit = addSet;
    $("choose-files").onclick = () => $("files").click();
    $("choose-folder").onclick = () => $("folder").click();
    $("choose-folder").hidden = !("webkitdirectory" in $("folder"));
    for (const id of ["files", "folder"]) $(id).onchange = event => {
        const files = Array.from(event.target.files);
        event.target.value = "";
        importFiles(files);
    };
    const area = document.querySelector("main");
    area.ondragover = event => {
        if (!event.dataTransfer.types.includes("Files")) return;
        event.preventDefault();
        if (!draft.items.length) area.dataset.drop = "true";
    };
    area.ondragleave = event => { if (!area.contains(event.relatedTarget)) delete area.dataset.drop; };
    area.ondrop = event => {
        if (!event.dataTransfer.files.length) return;
        event.preventDefault();
        delete area.dataset.drop;
        importFiles(Array.from(event.dataTransfer.files));
    };

    $("search").oninput = () => refresh(true);
    for (const button of document.querySelectorAll("[data-scope]")) button.onclick = () => {
        scope = button.dataset.scope;
        marked.clear();
        refresh(true);
    };
    $("clear-selection").onclick = () => { marked.clear(); refresh(); };
    $("preview-selected").onclick = playPreview;
    $("preview-dialog").addEventListener("close", () => {
        clearMedia($("preview-art"));
        $("preview-art").replaceChildren();
        dialogItem = null;
    });
    $("bulk-inclusion").onclick = () => {
        change(next => {
            for (const item of next.items) if (marked.has(item.id)) item.included = scope === "excluded";
            marked.clear();
        });
    };
    $("create").onclick = () => publishing?.open();
    for (const button of document.querySelectorAll("[data-close]")) button.onclick = () => $(button.dataset.close).close();
}

window.addEventListener("pageshow", event => {
    if (event.persisted) location.reload();
});

try {
    const account = await authorize();
    const unicode = await (await fetch("/emoji.json")).json();
    allowed = new Set(unicode.items);
    if (unicode.version !== "17.0" || allowed.size < 3900) throw new Error("emoji_invalid");
    configure();
    if (account) {
        publishing = setupPublication({
            bot: account.bot,
            snapshot: () => structuredClone(draft),
            prepare: (value, progress) => prepare(value, store, archive, progress)
        });
    }
    $("search").value = $("set-link").value = "";
    refresh();
    if (account?.source) await addSet(null, "https://7tv.app/emote-sets/" + account.source);
} catch (error) {
    notify(errorMessage(error));
}
