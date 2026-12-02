"use strict";
const el = id => document.getElementById(id);
const audio = el("audio"), seek = el("seek");
const pageSize = 40;
let data = {lines: [], terms: {}}, visible = [], current = null, page = 0;
let dirty = false, running = false, previousFilter = "pending";
let audioRequest, audioURL, peaks = [], clipStart = 0, frameLoading = false, requestedFrame = null;
const pending = row => !row.confirmed && (row.acoustic || row.risk);
function clock(seconds) {
    const ms = Math.max(0, Math.round(seconds * 1000));
    const parts = [Math.floor(ms / 3600000), Math.floor(ms / 60000) % 60, Math.floor(ms / 1000) % 60];
    return parts.map(x => String(x).padStart(2, "0")).join(":") + "." + String(ms % 1000).padStart(3, "0");
}
function message(text) { el("status").textContent = text; }
function action(fn) { return async () => { try { await fn(); } catch (error) { message(error.message); } }; }
async function api(route, body) {
    const options = body === undefined ? {} : {method:"POST", headers:{"Content-Type":"application/json"}, body:JSON.stringify(body)};
    const response = await fetch(route, options), reply = await response.json();
    if (!response.ok) throw Error(reply.error || "操作失败");
    return reply;
}
function allowLeave() { return !dirty || window.confirm("这句有尚未保存的修改。要放弃修改吗？"); }

function drawWave() {
    const canvas = el("wave"), ratio = window.devicePixelRatio || 1;
    const w = Math.round(canvas.clientWidth * ratio), h = Math.round(canvas.clientHeight * ratio);
    if (!w || !h) return;
    if (canvas.width !== w || canvas.height !== h) { canvas.width = w; canvas.height = h; }
    const ctx = canvas.getContext("2d");
    ctx.clearRect(0, 0, w, h);
    const fraction = audio.duration > 0 ? audio.currentTime / audio.duration : 0;
    if (!peaks.length) { ctx.fillStyle = "#505d62"; ctx.fillRect(0, h / 2, w, ratio); return; }
    const max = Math.max(.09, ...peaks), step = w / peaks.length;
    ctx.lineWidth = Math.max(ratio, Math.min(4 * ratio, step * .48));
    ctx.lineCap = "round";
    peaks.forEach((peak, i) => {
        const height = Math.max(ratio, (h - 6 * ratio) * peak / max);
        ctx.strokeStyle = (i + .5) / peaks.length <= fraction ? "#c6d3c9" : "#93a5a7";
        ctx.beginPath(); ctx.moveTo((i + .5) * step, (h - height) / 2); ctx.lineTo((i + .5) * step, (h + height) / 2); ctx.stroke();
    });
}
function wavePeaks(buffer) {
    // The local endpoint writes a mono PCM16 WAV, including the same lead-in as playback.
    const bytes = new DataView(buffer);
    for (let i = 12; i + 8 <= bytes.byteLength;) {
        const size = bytes.getUint32(i + 4, true), n = Math.min(size, bytes.byteLength - i - 8) >> 1;
        if (bytes.getUint32(i) === 0x64617461 && n) {
            const bins = new Array(Math.min(96, n)).fill(0);
            for (let j = 0; j < n; j++) {
                const bin = Math.floor(j * bins.length / n);
                bins[bin] = Math.max(bins[bin], Math.abs(bytes.getInt16(i + 8 + j * 2, true)) / 32768);
            }
            return bins;
        }
        i += 8 + size + (size % 2);
    }
    return [];
}
async function loadFrame(row) {
    // Coalesce fast keyboard navigation. Only the latest requested frame is displayed.
    requestedFrame = row;
    if (frameLoading) return;
    frameLoading = true;
    while (requestedFrame) {
        const next = requestedFrame;
        requestedFrame = null;
        const frame = new Image();
        frame.id = "frame"; frame.alt = "当前句对应的原片画面";
        frame.src = "frame/" + next.id;
        try {
            await frame.decode();
            if (current === next) {
                el("frame").replaceWith(frame); el("frameStatus").hidden = true;
            }
        } catch { if (current === next) el("frameStatus").textContent = "这处画面暂时无法预览"; }
    }
    frameLoading = false;
}
async function loadAudio(row) {
    audioRequest = new AbortController();
    const signal = audioRequest.signal;
    try {
        const response = await fetch("audio/" + row.id, {signal});
        if (!response.ok) throw Error();
        const bytes = await response.arrayBuffer();
        if (signal.aborted || current !== row) return;
        peaks = wavePeaks(bytes);
        audioURL = URL.createObjectURL(new Blob([bytes], {type:"audio/wav"}));
        audio.src = audioURL; drawWave();
    } catch { if (!signal.aborted && current === row) el("audioStatus").textContent = "原声暂时无法读取"; }
}
function drawTime() {
    seek.value = audio.currentTime || 0;
    el("playTime").textContent = current ? clock(clipStart + (audio.currentTime || 0)) : "—";
    seek.setAttribute("aria-valuetext", el("playTime").textContent);
    drawWave();
}
audio.onloadedmetadata = () => {
    if (!current || !Number.isFinite(audio.duration) || audio.duration <= 0) return;
    seek.disabled = el("play").disabled = false; seek.max = audio.duration;
    el("endTime").textContent = clock(clipStart + audio.duration);
    el("audioStatus").textContent = "当前句原声"; drawTime();
};
audio.onerror = () => { if (audio.getAttribute("src")) { el("audioStatus").textContent = "这段原声无法播放"; el("play").disabled = true; } };
audio.ontimeupdate = drawTime;
audio.onplay = audio.onpause = audio.onended = () => {
    el("play").textContent = audio.paused ? "▶" : "Ⅱ";
    el("play").setAttribute("aria-label", audio.paused ? "试听原声" : "暂停原声");
};
el("play").onclick = action(async () => { if (audio.paused) await audio.play(); else audio.pause(); });
seek.oninput = () => { audio.currentTime = Number(seek.value); drawTime(); };
new ResizeObserver(drawWave).observe(el("wave"));

function select(row) {
    current = row; dirty = false; requestedFrame = null;
    if (audioRequest) audioRequest.abort();
    audio.pause(); audio.removeAttribute("src"); audio.load();
    if (audioURL) { URL.revokeObjectURL(audioURL); audioURL = null; }
    peaks = []; drawWave(); seek.disabled = el("play").disabled = true; seek.value = 0;
    el("frame").hidden = true; el("frameStatus").hidden = false;
    el("frameStatus").textContent = row ? "正在读取原片画面…" : "选择对白后显示原片画面";
    el("caption").hidden = !row; el("editor").hidden = !row; el("empty").hidden = !!row;
    el("playTime").textContent = el("endTime").textContent = "—";
    el("audioStatus").textContent = row ? "正在读取原声…" : "当前句原声";
    if (!row) {
        el("empty").textContent = el("filter").value === "pending" ? "没有待核对的对白。可切换到「全部对白」逐句试听。" : "这部影片没有可编辑的对白。";
        return;
    }
    const index = visible.indexOf(row);
    el("number").textContent = "第 " + (data.lines.indexOf(row) + 1) + " 句";
    el("position").textContent = (index + 1) + " / " + visible.length;
    el("back").disabled = index <= 0; el("forward").disabled = index >= visible.length - 1;
    el("stamp").textContent = clock(row.start) + " – " + clock(row.end);
    el("source").value = row.source; el("chinese").value = row.chinese; el("caption").textContent = row.chinese;
    el("confirmed").checked = !!row.confirmed;
    el("note").textContent = [row.acoustic, row.risk, row.align_pending ? "已保存，导出时将重新校准这句" : "", row.source && !row.chinese ? "等待翻译" : ""].filter(Boolean).join(" · ");
    el("alt").textContent = row.alternative ? "整段参考听写：" + row.alternative : "";
    clipStart = Math.max(0, Math.round((row.start - .25) * 16000) / 16000);
    loadFrame(row); loadAudio(row);
}
function show(pageIndex, wanted) {
    visible = el("filter").value === "pending" ? data.lines.filter(pending) : data.lines;
    const index = visible.findIndex(row => row.id === wanted);
    if (index >= 0) pageIndex = Math.floor(index / pageSize);
    page = Math.max(0, Math.min(pageIndex, Math.ceil(visible.length / pageSize) - 1));
    const group = visible.slice(page * pageSize, (page + 1) * pageSize);
    const chosen = index >= 0 ? visible[index] : group[0];
    select(chosen); el("list").replaceChildren();
    for (const row of group) {
        const item = document.createElement("li"), button = document.createElement("button");
        const time = document.createElement("small"), title = document.createElement("strong");
        button.setAttribute("aria-current", String(row === chosen));
        time.textContent = clock(row.start) + (pending(row) ? "  ·  待核对" : "");
        title.textContent = row.chinese || row.source || "疑似人声"; button.append(time, title);
        button.onclick = () => {
            if (row !== current && !allowLeave()) return;
            if (row !== current) show(page, row.id);
            el("editTitle").focus({preventScroll:true}); window.scrollTo(0, 0);
        };
        item.append(button); el("list").append(item);
    }
    el("count").textContent = visible.length + " 条 · " + (visible.length ? page + 1 : 0) + "/" + Math.ceil(visible.length / pageSize) + " 页";
    el("prev").disabled = page === 0; el("next").disabled = (page + 1) * pageSize >= visible.length;
}
async function refresh(first = false) {
    const id = current?.id;
    data = await api("lines"); el("title").textContent = data.title; el("title").title = data.title;
    if (first && !data.lines.some(pending)) el("filter").value = "all";
    previousFilter = el("filter").value; show(page, id); el("terms").replaceChildren();
    for (const [source, target] of Object.entries(data.terms)) {
        const button = document.createElement("button"); button.textContent = source + " → " + target;
        button.onclick = () => { el("term").value = source; el("target").value = target; };
        el("terms").append(button);
    }
}
async function save(silent = false) {
    if (!current || (silent && !confirm("确认这段没有对白？重新导出时将移除这条对白字幕。"))) return;
    await api("save", {id:current.id, revision:current.revision, source:silent ? "" : el("source").value,
        chinese:silent ? "" : el("chinese").value, confirmed:silent || el("confirmed").checked});
    dirty = false; await refresh(); message("修改已保存在本机。重新导出后可在成片中看到。");
}
el("filter").onchange = () => {
    if (!allowLeave()) { el("filter").value = previousFilter; return; }
    previousFilter = el("filter").value; show(0);
};
for (const [id, delta] of [["prev", -1], ["next", 1]]) el(id).onclick = () => { if (allowLeave()) show(page + delta); };
for (const [id, delta] of [["back", -1], ["forward", 1]]) el(id).onclick = () => {
    const row = visible[visible.indexOf(current) + delta]; if (row && allowLeave()) show(page, row.id);
};
for (const id of ["source", "chinese", "confirmed"]) el(id).oninput = () => { dirty = true; el("caption").textContent = el("chinese").value; };
el("save").onclick = action(() => save()); el("silent").onclick = action(() => save(true));
el("add").onclick = action(async () => {
    const source = el("term").value.trim(), target = el("target").value.trim();
    if (!source || (!target && !Object.hasOwn(data.terms, source))) throw Error("请填写原文和中文译名。");
    if (!target && !confirm("确定移除这条译名吗？")) return;
    if (!allowLeave()) return;
    await api("term", {source, target}); el("term").value = el("target").value = ""; await refresh(); message("本片译名已保存。");
});
el("folder").onclick = action(() => api("folder", {}));
function setBusy(value) {
    running = value; for (const id of ["save", "silent", "export", "add", "source", "chinese", "confirmed"]) el(id).disabled = value;
}
async function watch() {
    const state = await api("status"), was = running; setBusy(!!state.running);
    if (state.running) { message(state.stage + "  " + Math.round((state.fraction || 0) * 100) + "%"); setTimeout(action(watch), 800); }
    else if (was || state.output || state.error) { if (was) await refresh(); message(state.error || ("成片已保存：" + state.output)); }
}
el("export").onclick = action(async () => {
    if (dirty) { if (!confirm("保存当前句的修改并导出成片？")) return; await save(); }
    await api("export", {}); setBusy(true); await watch();
});
window.onbeforeunload = event => { if (dirty) { event.preventDefault(); event.returnValue = ""; } };
action(async () => { await refresh(true); await watch(); })();
