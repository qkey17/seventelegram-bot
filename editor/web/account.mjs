import {api, setSession} from "./media.mjs";

const sessionKey = "7tg-editor-session";
const pairingKey = "7tg-editor-pairing";
const $ = id => document.getElementById(id);
const delay = ms => new Promise(resolve => setTimeout(resolve, ms));

function accept(result, privateChat = false) {
    sessionStorage.setItem("7tg-editor-private", privateChat ? "yes" : "no");
    sessionStorage.setItem(sessionKey, result.session);
    sessionStorage.removeItem(pairingKey);
    setSession(result.session);
    return result;
}

export async function authorize() {
    const mode = await (await fetch("/editor-mode.json", {cache:"no-store"})).json();
    if (!mode.bot) return null;
    const account = await login(mode);
    return {...account, bot: mode.bot};
}

async function login(mode) {
    const dialog = $("auth-dialog"), link = $("auth-link"), status = $("auth-status");
    dialog.addEventListener("cancel", event => event.preventDefault());
    const bridge = globalThis.Telegram?.WebApp;
    bridge?.ready?.();
    const data = bridge?.initData;
    const fragment = new URLSearchParams(location.hash.slice(1));
    const launch = fragment.get("launch"), enter = fragment.get("enter");
    if (launch || enter) history.replaceState(null, "", location.pathname + location.search);
    link.href = "https://t.me/" + mode.bot;
    const previous = sessionStorage.getItem(sessionKey);
    let pending = JSON.parse(sessionStorage.getItem(pairingKey) || "null");

    try {
        if (data && launch) return accept(await api("auth/mini", {data, launch}), true);
        if (enter && !data) {
            setSession(null);
            pending = await api("auth/browser", {launch:enter});
            sessionStorage.setItem(pairingKey, JSON.stringify(pending));
        }
        if (!pending && previous) {
            setSession(previous);
            try { return await api("auth/session", data ? {data} : {}); }
            catch { setSession(null); }
        }
        if (data) return accept(await api("auth/mini", {data}));
    } catch {
        status.textContent = "Ссылка на вход истекла. Откройте редактор ещё раз из личного чата.";
        link.textContent = "Открыть бота";
        dialog.showModal();
        return new Promise(() => {});
    }

    dialog.showModal();
    if (pending) {
        status.textContent = "Подтвердите вход в личном чате и вернитесь сюда.";
        link.textContent = "Подтвердить в Telegram";
        link.href += "?start=edit_" + pending.challenge;
        while (true) {
            await delay(1500);
            try {
                const result = await api("auth/exchange", pending);
                if (!result.pending) {
                    dialog.close();
                    return accept(result, true);
                }
            } catch (error) {
                if (error.message === "network") continue;
                sessionStorage.removeItem(pairingKey);
                status.textContent = "Срок подтверждения истёк. Откройте редактор из нового сообщения бота.";
                link.textContent = "Открыть бота";
                link.href = "https://t.me/" + mode.bot;
                break;
            }
        }
    } else {
        status.textContent = "Откройте личный чат с ботом и отправьте /editor или ссылку на набор 7TV.";
    }
    return new Promise(() => {});
}
