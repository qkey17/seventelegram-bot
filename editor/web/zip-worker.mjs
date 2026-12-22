import {buildZip, extractZip, indexZip} from "./zip.mjs";

self.onmessage = async ({data}) => {
    const {id, op, blob, entry, files} = data;
    try {
        let value;
        if (op === "index") value = await indexZip(blob);
        else if (op === "read") value = await extractZip(blob, entry);
        else if (op === "build") value = await buildZip(files);
        else throw new Error("worker_operation");
        self.postMessage({id, value});
    } catch (error) {
        self.postMessage({id, error: error.message});
    }
};
