import {api} from "./media.mjs";

const $ = id => document.getElementById(id);
const active = job => ["queued", "running"].includes(job.status);
const labels = {
    quota: "Достигнут лимит публикаций. Попробуйте позже.",
    busy: "Другое задание ещё выполняется. Повторите попытку позже.",
    publication_limit: "В наборе может быть до 200 эмодзи.",
    publication_name: "Telegram отклонил имя. Выберите другое короткое имя.",
    publication_taken: "Имя уже занято. Выберите другое короткое имя.",
    publication_plan: "Проверьте название и состав набора.",
    publication_exists: "Этот запрос уже отправлен с другими параметрами.",
    publication_integrity: "Ошибка проверки файла. Откройте исходные файлы заново.",
    publication_media: "Один из файлов не прошёл проверку.",
    publication_telegram: "Telegram отклонил операцию.",
    auth_required: "Сеанс истёк. Откройте редактор из личного чата.",
    write_denied: "Откройте личный чат с ботом и разрешите ему отправлять сообщения."
};

function showLink(part) {
    const link = document.createElement("a");
    link.href = part.url;
    link.rel = "noopener noreferrer";
    link.target = "_blank";
    link.textContent = part.title + " · " + part.count;
    const li = document.createElement("li");
    li.append(link);
    return li;
}

async function allowMessages() {
    const mini = globalThis.Telegram?.WebApp;
    if (!mini?.initData || mini.initDataUnsafe?.user?.allows_write_to_pm ||
        sessionStorage.getItem("7tg-editor-private") === "yes") return;
    if (!mini.requestWriteAccess || !await new Promise(resolve => {
        try { mini.requestWriteAccess(resolve); }
        catch { resolve(false); }
    })) {
        throw new Error("write_denied");
    }
    sessionStorage.setItem("7tg-editor-private", "yes");
}

export function setupPublication({snapshot, prepare, bot}) {
    const dialog = $("publish-dialog"), meter = $("publish-progress"), status = $("publish-status");
    const fields = $("publication-fields"), submit = $("confirm-publication"), close = $("stop-publication");
    const title = $("publication-title"), name = $("publication-name"), links = $("published-links");
    const suffix = "_by_" + bot, max = 64 - suffix.length;
    const preview = () => { $("link-preview").textContent = "t.me/addemoji/" + (name.value || "…") + suffix; };
    $("name-help").textContent = "От 1 до " + max + " символов. Начните с латинской буквы. Цифры и одиночные подчёркивания допустимы внутри имени.";
    title.value = name.value = "";
    name.oninput = () => {
        preview();
        status.textContent = "";
    };
    title.oninput = () => { status.textContent = ""; };
    preview();

    // Retry the same submission within this document, including a lost confirm reply.
    let attempt, busy = false, watching = 0;
    function lock(value) {
        busy = value;
        close.disabled = submit.disabled = title.disabled = name.disabled = value;
    }
    dialog.oncancel = event => { if (busy) event.preventDefault(); };
    dialog.onclose = () => { watching++; };
    close.onclick = () => dialog.close();

    function render(job) {
        const retryName = ["publication_taken", "publication_name"].includes(job.reason);
        fields.hidden = submit.hidden = !retryName;
        meter.hidden = !active(job);
        meter.max = job.total;
        meter.value = job.sent;
        links.replaceChildren(...job.parts.map(showLink));
        links.hidden = !job.parts.length;
        if (active(job)) {
            status.textContent = "Задание принято. Можно закрыть редактор. Итог придёт в личный чат с ботом. Готово " +
                job.sent + " из " + job.total + ".";
        } else if (job.status === "done") {
            status.textContent = "Набор создан. Привязки эмодзи можно изменить через @Stickers.";
        } else if (job.status === "review") {
            status.textContent = "Требуется сверка с Telegram. Не запускайте создание повторно.";
        } else {
            status.textContent = labels[job.reason] || "Создание набора остановлено.";
        }
        if (retryName) {
            attempt = null;
            submit.textContent = "Создать набор";
            name.focus();
        }
    }

    async function watch(job) {
        const ticket = ++watching;
        while (dialog.open && ticket === watching) {
            attempt.result = job;
            render(job);
            if (!active(job)) return;
            await new Promise(resolve => setTimeout(resolve, 1200));
            if (!dialog.open || ticket !== watching) return;
            try { job = await api("publication/" + job.id + "/status", {}, AbortSignal.timeout(20000)); }
            catch { return; } // Chat delivery does not depend on polling.
        }
    }

    async function confirm(id) {
        const prefix = "publication/" + id + "/";
        try { return await api(prefix + "confirm", {}, AbortSignal.timeout(20000)); }
        catch (error) {
            // The response may have been lost after the commit.
            const job = await api(prefix + "status", {}, AbortSignal.timeout(20000));
            if (job.status !== "staging") return job;
            if (labels[error.message]) throw error;
            return api(prefix + "confirm", {}, AbortSignal.timeout(20000));
        }
    }

    $("publish-form").onsubmit = async event => {
        event.preventDefault();
        if (busy || submit.hidden) return;
        const draft = snapshot(), chosen = draft.items.filter(item => item.included);
        if (attempt?.confirming && !attempt.result) {
            lock(true);
            try { void watch(await confirm(attempt.confirming)); }
            catch (error) { status.textContent = labels[error.message] || "Не удалось проверить статус. Повторите попытку."; }
            finally { lock(false); }
            return;
        }
        if (!chosen.length || chosen.length > 200) return;
        const display = title.value.trim(), base = name.value;
        if (!display || [...display].length > 64 || /[\p{Cc}\p{Cs}]/u.test(display)) {
            status.textContent = "Введите название от 1 до 64 символов.";
            title.focus();
            return;
        }
        if (base.length > max || !/^[A-Za-z][A-Za-z0-9]*(?:_[A-Za-z0-9]+)*$/u.test(base)) {
            status.textContent = "Проверьте короткое имя. Нельзя заканчивать его подчёркиванием или ставить два подряд.";
            name.focus();
            return;
        }
        const key = JSON.stringify([draft.revision, display, base]);
        if (attempt?.key !== key) attempt = {key, id: crypto.randomUUID()};
        lock(true);
        const progress = (step, total, stage) => {
            meter.hidden = false;
            meter.max = total;
            meter.value = step;
            status.textContent = stage + " · " + step + " из " + total + ". Пока не закрывайте редактор.";
        };
        try {
            await allowMessages();
            progress(0, chosen.length, "Подготовка");
            const prepared = await prepare(draft, progress);
            if (prepared.failures.length) {
                status.textContent = "Не удалось подготовить «" + prepared.failures[0].name + "». Проверьте файл или исключите его.";
                return;
            }
            const seen = new Map(), items = [];
            for (const entry of prepared.entries) {
                if (seen.has(entry.sha256)) {
                    status.textContent = "Одинаковые файлы «" + seen.get(entry.sha256) + "» и «" + entry.name +
                        "». Исключите один из них.";
                    return;
                }
                seen.set(entry.sha256, entry.name);
                items.push({sha256: entry.sha256, format: entry.format, size: entry.size,
                    emojis: entry.emojis.length ? entry.emojis : ["😀"]});
            }
            const job = await api("publication/stage", {draft: attempt.id, revision: draft.revision,
                name: base, title: display, items}, AbortSignal.timeout(30000));
            if (job.status !== "staging") {
                void watch(job);
                return;
            }
            for (const [index, entry] of prepared.entries.entries()) {
                progress(index + 1, items.length, "Загрузка");
                await api("publication/" + job.id + "/file/" + index, entry.blob, AbortSignal.timeout(60000), entry.receipt);
            }
            attempt.confirming = job.id;
            status.textContent = "Подтверждаем задание. Пока не закрывайте редактор.";
            void watch(await confirm(attempt.confirming));
        } catch (error) {
            status.textContent = labels[error.message] || (attempt.confirming ?
                "Ответ сервера потерян. Проверьте статус этого же задания." :
                "Не удалось отправить файлы. Проверьте соединение и повторите попытку.");
            if (attempt?.confirming) {
                fields.hidden = true;
                submit.textContent = "Проверить статус";
            }
        } finally {
            if (!attempt?.result) meter.hidden = true;
            lock(false);
        }
    };

    return {open() {
        if (busy || dialog.open) return;
        const count = snapshot().items.filter(item => item.included).length;
        if (!count || count > 200) return;
        dialog.showModal();
        if (attempt?.result) void watch(attempt.result);
        else if (!attempt?.confirming) {
            status.textContent = count + " эмодзи";
            submit.textContent = "Создать набор";
        }
    }};
}
