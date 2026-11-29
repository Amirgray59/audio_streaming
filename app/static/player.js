"use strict";

const audio = document.getElementById("audio-player");
const playButton = document.getElementById("play-button");
const message = document.getElementById("playback-message");
const statusLabels = {
  waiting: "در انتظار دریافت صدای فرستنده",
  streaming: "پخش زنده برقرار است",
  offline: "فرستنده در حال حاضر متصل نیست",
  retrying: "در حال برقراری دوباره پخش",
  error: "سرویس موقتاً در دسترس نیست"
};
let wantsPlayback = false;
let starting = false;

async function startAudio() {
  if (starting || !wantsPlayback) return;
  starting = true;
  audio.src = "/live.mp3";
  try {
    await audio.play();
    message.textContent = "در حال دریافت صدای زنده";
  } catch {
    message.textContent = "پخش برقرار نشد. پس از اتصال فرستنده دوباره تلاش می‌کنیم.";
  } finally {
    starting = false;
  }
}

playButton.addEventListener("click", async () => {
  wantsPlayback = !wantsPlayback;
  playButton.textContent = wantsPlayback ? "توقف پخش" : "شروع پخش";
  if (wantsPlayback) {
    await startAudio();
  } else {
    audio.pause();
    audio.removeAttribute("src");
    audio.load();
    message.textContent = "پخش متوقف شد.";
  }
});

audio.addEventListener("playing", () => document.body.classList.add("playing"));
for (const eventName of ["pause", "waiting", "ended", "error"]) {
  audio.addEventListener(eventName, () => document.body.classList.remove("playing"));
}

async function updateStatus() {
  try {
    const response = await fetch("/api/v1/stream/status", {
      cache: "no-store", signal: AbortSignal.timeout(4000)
    });
    if (!response.ok) throw new Error("Status unavailable");
    const status = await response.json();
    const state = Object.hasOwn(statusLabels, status.state) ? status.state : "error";
    document.getElementById("status-label").textContent = statusLabels[state];
    document.getElementById("status-dot").className = `dot ${state}`;
    document.getElementById("listener-count").textContent = Number(status.listeners).toLocaleString("fa-IR");
    document.getElementById("last-audio").textContent = status.last_audio_at
      ? new Date(status.last_audio_at).toLocaleTimeString("fa-IR", { hour: "2-digit", minute: "2-digit" })
      : "هنوز دریافت نشده";
    if (state === "streaming" && wantsPlayback && (audio.paused || audio.error)) {
      await startAudio();
    }
  } catch {
    document.getElementById("status-label").textContent = "ارتباط با سرور برقرار نیست";
    document.getElementById("status-dot").className = "dot error";
  } finally {
    setTimeout(updateStatus, 3000);
  }
}

updateStatus();

